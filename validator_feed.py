"""Monitor MonadInfra's public validator snapshots independently of local RPC."""
import http.client
import json
import re
import time
import urllib.request

NETWORKS = {"testnet": "10143", "mainnet": "143"}
POLL = 300
MAX_AGE = 1200
MAX_BYTES = 4 * 1024 * 1024

TEXT = {
    "state": ("checks", "статус проверок", "Prüfstatus"),
    "set": ("active set", "активный набор", "aktives Set"),
    "window": ("rotation window", "окно ротации", "Rotationsfenster"),
    "sync": ("in sync", "синхронизация", "synchron"),
    "yes": ("yes", "да", "ja"), "no": ("no", "нет", "nein"),
    "in": ("in", "внутри", "drin"), "out": ("out", "вне", "draußen"),
    "unknown": ("unknown", "нет данных", "unbekannt"),
    "source": ("external data", "внешние данные", "externe Daten"),
    "ok": ("available again", "снова доступны", "wieder verfügbar"),
    "stale": ("snapshot older than 20 min", "снимок старше 20 минут", "Snapshot älter als 20 Min."),
    "unavailable": ("download failed", "не удалось загрузить JSON", "Download fehlgeschlagen"),
    "invalid": ("invalid snapshot", "некорректный снимок", "ungültiger Snapshot"),
    "missing": ("validator key missing", "ключ валидатора отсутствует в снимке", "Validatorkey fehlt im Snapshot"),
    "older": ("publication went backwards", "получен более ранний снимок", "älterer Stand empfangen"),
    "waiting": ("awaiting first snapshot", "ожидается первый снимок", "warte auf ersten Snapshot"),
    "last": ("last observation", "последнее наблюдение", "letzte Beobachtung"),
    "no_metrics": ("no metrics", "нет метрик", "keine Metriken"),
    "wrong_version": ("version differs from recommendation", "версия отличается от рекомендованной", "abweichende Version"),
    "out_of_sync": ("node out of sync", "нода отстаёт", "Node nicht synchron"),
    "proposing_timeout": ("no successful proposals", "нет успешных предложений блоков", "keine erfolgreichen Blockvorschläge"),
    "no_info": ("registry record missing", "нет данных в реестре", "Registereintrag fehlt"),
    "decommissioned": ("marked decommissioned", "отмечен вывод из эксплуатации", "als stillgelegt markiert"),
}

class FeedError(ValueError):
    pass


def phrase(key, lang):
    return TEXT[key][{"en": 0, "ru": 1, "de": 2}.get(lang, 0)]


def fetch(network):
    url = "https://bucket.monadinfra.com/validator-data/" + network + ".json"
    request = urllib.request.Request(url, headers={"User-Agent": "Monad-Validator-Monitor/1.0", "Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=5) as response:
        body = response.read(MAX_BYTES + 1)
    if len(body) > MAX_BYTES:
        raise FeedError("invalid")
    return json.loads(body)


def parse(doc, network, secp, now, previous):
    if (not isinstance(doc, dict) or doc.get("network") != network
            or str(doc.get("chain_id")) != NETWORKS[network]):
        raise FeedError("invalid")
    timestamps = set()
    for pub_key, source_key in (("published_at_epoch", "fetched_at_epoch"),
                                ("published_at_ts", "generated_at_ts")):
        if pub_key not in doc and source_key not in doc:
            continue
        pub, fetched = doc.get(pub_key), doc.get(source_key)
        if not all(type(v) is int and 0 < v <= now + 60 for v in (pub, fetched)) or fetched > pub:
            raise FeedError("invalid")
        timestamps.add((pub, fetched))
    # During a schema transition, both complete pairs must describe the same snapshot.
    if len(timestamps) != 1:
        raise FeedError("invalid")
    pub, fetched = timestamps.pop()
    if now - fetched > MAX_AGE:
        raise FeedError("stale")
    if previous and (pub < previous["published"] or fetched < previous["fetched"]):
        raise FeedError("older")
    rows = doc.get("validators")
    if not isinstance(rows, list) or not rows or doc.get("count") != len(rows):
        raise FeedError("invalid")
    matches = [r for r in rows if r["secp"].lower() == secp]
    if not matches:
        raise FeedError("missing")
    if len(matches) != 1:
        raise FeedError("invalid")
    row = matches[0]
    status = row["compliance"]["status"]
    reasons = row["compliance"]["reasons"]
    member = row["staking"]["in_consensus"]
    sync = row["metrics"].get("in_sync")
    window = row["rotation"].get("window")
    if (status not in ("green", "amber", "red", "dark") or type(member) is not bool
            or type(row["id"]) is not int or not isinstance(reasons, list)
            or (sync is not None and type(sync) is not bool)):
        raise FeedError("invalid")
    labels = {}
    for reason in reasons:
        code = reason["code"]
        if not isinstance(code, str) or not code or not isinstance(reason.get("name"), str):
            raise FeedError("invalid")
        labels[code] = " ".join(reason["name"].split())[:100] or code[:80]
    return {"published": pub, "fetched": fetched, "id": row["id"], "status": status,
            "reasons": labels, "member": member, "sync": sync,
            "window": window if window in ("in", "out") else "unknown"}


def health(row, lang):
    names = [phrase(code, lang) if code in TEXT else row["reasons"][code]
             for code in sorted(row["reasons"])]
    detail = " — " + ", ".join(names) if names else ""
    return phrase("state", lang) + ": " + row["status"] + detail


def rotation(row, lang):
    sync = "unknown" if row["sync"] is None else ("yes" if row["sync"] else "no")
    return ", ".join(phrase(k, lang) + ": " + phrase(v, lang) for k, v in (
        ("set", "in" if row["member"] else "out"), ("window", row["window"]), ("sync", sync)))


def describe(state, lang, now):
    network = state["network"]
    row = state.get("row")
    lines = ["MonadInfra · " + network]
    issue = state.get("issue")
    if not issue and row and now - row["fetched"] > MAX_AGE:
        issue = "stale"
    if issue:
        lines.append("⚠️ " + phrase("source", lang) + ": " + phrase(issue, lang))
    if row:
        stamp = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(row["fetched"]))
        lines.extend([phrase("last", lang) + " · " + stamp, health(row, lang), rotation(row, lang)])
    elif not issue:
        lines.append(phrase("waiting", lang))
    return "\n".join(lines)


def poll(st, network, secp, lang, now):
    """Persist only validated observations. Failed reads never alter node health."""
    if not network and not secp:
        return []
    if network not in NETWORKS or not re.fullmatch(r"0[23][a-f0-9]{64}", secp):
        raise ValueError("Invalid validator feed network or public key")
    state = st.get("validator_feed", {})
    if state.get("network") != network or state.get("secp") != secp:
        state = st["validator_feed"] = {"network": network, "secp": secp}
    if "polled" in state and 0 <= now - state["polled"] < POLL:
        return []
    state["polled"] = now
    prev = state.get("row")
    try:
        row = parse(fetch(network), network, secp, now, prev)
    except FeedError as exc:
        issue = str(exc)
    except (KeyError, ValueError, AttributeError, TypeError, RecursionError):
        issue = "invalid"
    except (OSError, EOFError, http.client.HTTPException):
        issue = "unavailable"
    else:
        issue = None
    prefix = "MonadInfra · " + network
    if issue:
        state["failures"] = state.get("failures", 0) + 1
        if ((issue == "stale" or state["failures"] >= 2)
                and state.get("issue") != issue):
            state["issue"] = issue
            return ["⚠️ " + prefix + " · " + phrase("source", lang) + ": " + phrase(issue, lang)]
        return []
    alerts = []
    if state.pop("issue", None):
        alerts.append("✅ " + prefix + " · " + phrase("source", lang) + ": " + phrase("ok", lang))
    state["failures"] = 0
    prefix += " · #" + str(row["id"])
    if ((prev is None and row["status"] != "green") or
            (prev and (prev["status"] != row["status"] or prev["reasons"].keys() != row["reasons"].keys()))):
        icon = {"green": "✅", "amber": "🟡", "red": "🔴", "dark": "⚪"}[row["status"]]
        alerts.append(icon + " " + prefix + " · " + health(row, lang))
    if prev and (prev["member"], prev["window"]) != (row["member"], row["window"]):
        alerts.append("ℹ️ " + prefix + " · " + rotation(row, lang))
    state["row"] = row
    return alerts
