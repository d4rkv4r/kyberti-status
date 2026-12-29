#!/usr/bin/env python3
"""Monitor de disponibilidade EXTERNO à VM (roda no GitHub Actions a cada 5 min; ver README.md).

1. Checa as URLs públicas (CHECKS) e, se STATUS_URL estiver definido, o status que a VM publica a cada 15 min
   (infra: deploy/status/publish.sh -> OCI Object Storage, lido por um pre-authenticated request só leitura):
   status recente (VM viva), backup diário recente e sem falha, disco abaixo do limite.
2. Uma checagem só conta como falha se falhar DUAS vezes seguidas (de novo após RETRY_SECONDS).
3. Alerta = UMA issue aberta com o rótulo "alerta" (o GitHub manda e-mail ao dono). Mudou o conjunto de falhas:
   comentário na issue. Tudo voltou: comentário + issue fechada.

Variáveis: GH_REPO/GH_TOKEN (gh CLI), STATUS_URL (segredo; nunca é impresso), SIMULATE_URL (URL extra só desta
execução, para simular falha), STATE_FILE (teste local: guarda o estado num JSON em vez de usar issues),
RETRY_SECONDS (padrão 60).
"""
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

CHECKS = [  # (nome, url, texto que o corpo precisa conter ou None)
    ("KyberTI Security - API (api + banco)", "https://app.kyberti.com/api/healthz", '"ok":true'),
    ("KyberTI Security - app", "https://app.kyberti.com/", None),
    ("KyberTI - site", "https://kyberti.com/", None),
    ("KyberCare - site", "https://kybercare.com.br/", None),
    ("KyberCare - app", "https://app.kybercare.com.br/healthz", '"ok":true'),
    ("KyberCare - API (api + banco)", "https://app.kybercare.com.br/api/health", '"ok":true'),
    ("KyberCare - agendamento online", "https://agendar.kybercare.com.br/healthz", '"ok":true'),
]
STATUS_MAX_AGE = timedelta(minutes=50)  # a VM publica a cada 15 min
BACKUP_MAX_AGE = timedelta(hours=27)    # backup diário 03:30 BRT (+ até 10 min)
DISK_MAX_PCT = 85
LABEL = "alerta"
TITLE = "[alerta] Produção com falha"
UA = "kyberti-uptime/1.0 (GitHub Actions)"
BRT = timezone(timedelta(hours=-3))


def now():
    return datetime.now(timezone.utc)


def fmt(dt):
    return dt.astimezone(BRT).strftime("%d/%m/%Y %H:%M") + " (Brasília)"


def fetch(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Cache-Control": "no-cache"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read(200_000).decode("utf-8", "replace"), None
    except urllib.error.HTTPError as e:
        return e.code, "", f"HTTP {e.code}"
    except Exception as e:  # timeout, DNS, TLS... (mensagem sem a URL)
        return None, "", type(e).__name__ + (f": {getattr(e, 'reason', '')}" if getattr(e, "reason", None) else "")


def check_url(url, must):
    t0 = time.monotonic()
    code, body, err = fetch(url)
    ms = int((time.monotonic() - t0) * 1000)
    if err:
        return err
    if not (200 <= code < 400):
        return f"HTTP {code}"
    if must and must not in body.replace(" ", ""):
        return f"HTTP {code}, mas o corpo não contém {must}"
    print(f"   ok {code} {ms} ms")
    return None


def parse_ts(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00")) if s else None


def status_checks(status_url):
    """Checagens a partir do status/vm.json da VM. Retorna {nome: erro ou None}."""
    out = {}
    code, body, err = fetch(status_url)
    if err or code != 200:
        out["VM - status publicado"] = f"não consegui ler o status ({err or f'HTTP {code}'})"
        return out
    try:
        s = json.loads(body)
        at = parse_ts(s["at"])
    except Exception:
        out["VM - status publicado"] = "status ilegível"
        return out
    age = now() - at
    out["VM - status publicado"] = None if age <= STATUS_MAX_AGE else f"a VM não publica status desde {fmt(at)} (timer parado ou VM fora do ar)"
    last = parse_ts(s.get("backupLastSuccess") or "")
    res = s.get("backupResult") or "unknown"
    if res not in ("success", ""):
        out["Backup diário"] = f"a última execução do backup terminou com '{res}'" + (f"; último sucesso {fmt(last)}" if last else "")
    elif not last or now() - last > BACKUP_MAX_AGE:
        out["Backup diário"] = "nenhum backup concluído nas últimas 27 h" + (f" (último: {fmt(last)})" if last else "")
    else:
        out["Backup diário"] = None
    disk = s.get("diskPct")
    out["Disco da VM"] = None if isinstance(disk, (int, float)) and disk < DISK_MAX_PCT else f"disco em {disk}% (limite {DISK_MAX_PCT}%)"
    print(f"   status: publicado há {int(age.total_seconds() // 60)} min, backup {res} em {last and fmt(last)}, disco {disk}%, "
          f"memória {s.get('memPct')}%, containers unhealthy {s.get('unhealthy')}")
    return out


def run_all(extra):
    res = {}
    for name, url, must in CHECKS + extra:
        print(f"-> {name}")
        res[name] = check_url(url, must)
        if res[name]:
            print(f"   FALHOU: {res[name]}")
    if os.environ.get("STATUS_URL"):
        print("-> status da VM")
        res.update(status_checks(os.environ["STATUS_URL"]))
    else:
        print("-> status da VM: STATUS_URL não definido, pulando")
    return res


# ------------------------------------------------------------------ estado: issue no GitHub ou arquivo local

class IssueState:
    def gh(self, *args, input=None):
        r = subprocess.run(["gh", *args], capture_output=True, text=True, input=input)
        if r.returncode:
            sys.exit(f"gh {' '.join(args[:2])} falhou: {r.stderr.strip()}")
        return r.stdout

    def load(self):
        issues = json.loads(self.gh("issue", "list", "--label", LABEL, "--state", "open", "--json", "number,title,body", "--limit", "5"))
        mine = [i for i in issues if i["title"] == TITLE]
        if not mine:
            return None
        failing = []
        # o conjunto atual de falhas fica num comentário HTML no fim do corpo / do último comentário
        marker = self.gh("issue", "view", str(mine[0]["number"]), "--json", "body,comments", "-q", "[.body] + [.comments[].body] | map(select(contains(\"<!--falhas:\"))) | last // \"\"").strip()
        if "<!--falhas:" in marker:
            failing = json.loads(marker.split("<!--falhas:")[1].split("-->")[0])
        return {"number": mine[0]["number"], "failing": failing}

    def ensure_label(self):
        subprocess.run(["gh", "label", "create", LABEL, "--color", "B60205", "--description", "Falha em produção (monitor externo)"],
                       capture_output=True, text=True)

    def open(self, text):
        self.ensure_label()
        self.gh("issue", "create", "--title", TITLE, "--label", LABEL, "--body-file", "-", input=text)

    def comment(self, st, text):
        self.gh("issue", "comment", str(st["number"]), "--body-file", "-", input=text)

    def close(self, st, text):
        self.comment(st, text)
        self.gh("issue", "close", str(st["number"]))


class FileState(IssueState):  # teste local, sem GitHub
    def __init__(self, path):
        self.path = path

    def load(self):
        try:
            d = json.load(open(self.path))
        except FileNotFoundError:
            return None
        return d if d.get("open") else None

    def _save(self, d, text, action):
        json.dump(d, open(self.path, "w"))
        print(f"\n[STATE_FILE] {action}:\n{text}")

    def open(self, text):
        self._save({"open": True, "number": 0, "failing": json.loads(text.split("<!--falhas:")[1].split("-->")[0])}, text, "ABRIRIA a issue")

    def comment(self, st, text):
        st["failing"] = json.loads(text.split("<!--falhas:")[1].split("-->")[0])
        self._save({"open": True, **st}, text, "COMENTARIA na issue")

    def close(self, st, text):
        self._save({"open": False}, text, "FECHARIA a issue")


def main():
    extra = []
    if os.environ.get("SIMULATE_URL"):
        extra.append(("SIMULAÇÃO (execução manual)", os.environ["SIMULATE_URL"], None))
    first = run_all(extra)
    failing = {k: v for k, v in first.items() if v}
    if failing:
        wait = int(os.environ.get("RETRY_SECONDS", "60"))
        print(f"\n{len(failing)} falha(s); conferindo de novo em {wait} s (só alerta se falhar duas vezes seguidas)")
        time.sleep(wait)
        names = set(failing)
        second = run_all([e for e in extra if e[0] in names])
        failing = {k: second.get(k) for k in failing if second.get(k)}

    state = FileState(os.environ["STATE_FILE"]) if os.environ.get("STATE_FILE") else IssueState()
    st = state.load()
    cur = sorted(failing)
    marker = f"\n<!--falhas:{json.dumps(cur, ensure_ascii=False)}-->"
    lines = "\n".join(f"- **{k}**: {v}" for k, v in sorted(failing.items()))
    run = os.environ.get("GITHUB_SERVER_URL", "") and f"\n\nExecução: {os.environ['GITHUB_SERVER_URL']}/{os.environ['GITHUB_REPOSITORY']}/actions/runs/{os.environ['GITHUB_RUN_ID']}"

    if cur and not st:
        state.open(f"Falhou duas vezes seguidas em {fmt(now())}:\n\n{lines}\n\nA issue é fechada sozinha quando tudo voltar.{run}{marker}")
    elif cur and st and cur != sorted(st["failing"]):
        back = sorted(set(st["failing"]) - set(cur))
        state.comment(st, f"Situação mudou em {fmt(now())}:\n\n{lines}" + (f"\n\nVoltaram: {', '.join(back)}" if back else "") + f"{run}{marker}")
    elif not cur and st:
        state.close(st, f"Tudo voltou ao normal em {fmt(now())}.{run}\n<!--falhas:[]-->")
    print("\nresultado:", ("FALHAS: " + ", ".join(cur)) if cur else "tudo ok")


if __name__ == "__main__":
    main()
