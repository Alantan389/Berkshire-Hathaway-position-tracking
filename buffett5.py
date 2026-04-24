import requests, pandas as pd, xml.etree.ElementTree as ET, re
import smtplib, os, json, logging
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from datetime import datetime

# ── Configuration ────────────────────────────────────────────────────────────
INVESTMENT       = int(os.environ.get("BUFFETT_INVESTMENT", "2000"))
EMAIL_FROM       = os.environ.get("BUFFETT_EMAIL_FROM", "tanjunwei1@hotmail.com")
EMAIL_TO         = os.environ.get("BUFFETT_EMAIL_TO", "tanjunwei1@hotmail.com")
EMAIL_PASS       = os.environ.get("BUFFETT_EMAIL_PASS", "")
STATE_FILE       = os.path.expanduser("~/buffett_state.json")
HISTORY_FILE     = os.path.expanduser("~/buffett_history.json")
CHANGE_THRESHOLD = float(os.environ.get("BUFFETT_CHANGE_THRESHOLD", "0.10"))  # 10%
# ─────────────────────────────────────────────────────────────────────────────

SEC  = "https://www.sec.gov"
DATA = "https://data.sec.gov"
CIK  = "0001067983"
HDR  = {"User-Agent": "BuffettTracker research@example.com", "Accept-Encoding": "gzip, deflate"}

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger(__name__)


def get_filings():
    try:
        resp = requests.get(f"{DATA}/submissions/CIK{CIK}.json", headers=HDR, timeout=30)
        resp.raise_for_status()
        data = resp.json()
    except Exception as e:
        log.error(f"Failed to fetch SEC filings: {e}")
        return []

    recent, out = data["filings"]["recent"], []
    for i, form_type in enumerate(recent["form"]):
        if form_type == "13F-HR":
            out.append({
                "acc":    recent["accessionNumber"][i],
                "filed":  recent["filingDate"][i],
                "report": recent["reportDate"][i],
            })
            if len(out) == 2:
                break
    return out


def get_holdings(acc):
    cik = CIK.lstrip("0")
    a   = acc.replace("-", "")
    idx_url = f"{SEC}/Archives/edgar/data/{cik}/{a}/{acc}-index.htm"

    try:
        resp = requests.get(idx_url, headers=HDR, timeout=30)
        resp.raise_for_status()
    except Exception as e:
        log.error(f"Failed to fetch index for {acc}: {e}")
        return pd.DataFrame()

    xml_filename = None
    for m in re.findall(r'/Archives/edgar/data/\d+/\d+/([^/"\'<>\s]+\.xml)', resp.text):
        if "primary" not in m.lower() and "/" not in m:
            xml_filename = m
            break

    if not xml_filename:
        log.error(f"Could not find XML file in index for {acc}")
        return pd.DataFrame()

    xml_url = f"{SEC}/Archives/edgar/data/{cik}/{a}/{xml_filename}"
    log.info(f"Downloading {xml_filename}")

    try:
        xml_resp = requests.get(xml_url, headers=HDR, timeout=60)
        xml_resp.raise_for_status()
    except Exception as e:
        log.error(f"Failed to download XML for {acc}: {e}")
        return pd.DataFrame()

    return parse_xml(xml_resp.text)


def parse_xml(xml_text):
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as e:
        log.error(f"XML parse error: {e}")
        return pd.DataFrame()

    rows = []
    for ns in [
        {"ns": "http://www.sec.gov/edgar/document/thirteenf/informationtable"},
        {"ns": "http://www.sec.gov/edgar/document/thirteenf/informationTable"},
    ]:
        records = root.findall(".//ns:infoTable", ns)
        if not records:
            continue

        for rec in records:
            def get_text(tag, _ns=ns, _rec=rec):
                node = _rec.find(f"ns:{tag}", _ns)
                return node.text.strip() if node is not None and node.text else None

            def get_nested(outer, inner, _ns=ns, _rec=rec):
                outer_node = _rec.find(f"ns:{outer}", _ns)
                if outer_node is None:
                    return None
                inner_node = outer_node.find(f"ns:{inner}", _ns)
                return inner_node.text.strip() if inner_node is not None and inner_node.text else None

            rows.append({
                "name":   get_text("nameOfIssuer"),
                "cusip":  get_text("cusip"),
                "value":  int(get_text("value") or 0) * 1000,  # SEC reports in thousands
                "shares": int(get_nested("shrsOrPrnAmt", "sshPrnamt") or 0),
            })
        break

    if not rows:
        log.warning("No holdings parsed — SEC XML namespace may have changed")

    return pd.DataFrame(rows)


def enrich_with_metadata(df):
    """Add sector and market cap via OpenFIGI (CUSIP → ticker) + yfinance."""
    import yfinance as yf

    cusips = df["cusip"].dropna().unique().tolist()
    ticker_map = {}

    try:
        # OpenFIGI allows 100 CUSIPs per request, no API key required
        for i in range(0, len(cusips), 100):
            batch = [{"idType": "ID_CUSIP", "idValue": c} for c in cusips[i:i + 100]]
            resp = requests.post(
                "https://api.openfigi.com/v3/mapping",
                json=batch,
                headers={"Content-Type": "application/json"},
                timeout=30,
            )
            if resp.status_code == 200:
                for cusip, result in zip(cusips[i:i + 100], resp.json()):
                    if result.get("data"):
                        ticker_map[cusip] = result["data"][0].get("ticker")
    except Exception as e:
        log.warning(f"OpenFIGI lookup failed: {e}")

    sectors, market_caps = {}, {}
    for cusip, ticker in ticker_map.items():
        if not ticker:
            continue
        try:
            info = yf.Ticker(ticker).info
            sectors[cusip]     = info.get("sector", "")
            market_caps[cusip] = info.get("marketCap", 0)
        except Exception:
            pass

    df = df.copy()
    df["sector"]     = df["cusip"].map(sectors).fillna("")
    df["market_cap"] = df["cusip"].map(market_caps).fillna(0)
    return df


def detect_changes(cur_df, prev_df):
    """Return (new_positions, closed_positions, resized_positions) DataFrames."""
    cur_cusips  = set(cur_df["cusip"].dropna())
    prev_cusips = set(prev_df["cusip"].dropna())

    new_positions    = cur_df[cur_df["cusip"].isin(cur_cusips - prev_cusips)].sort_values("value", ascending=False)
    closed_positions = prev_df[prev_df["cusip"].isin(prev_cusips - cur_cusips)].sort_values("value", ascending=False)

    # Compare share counts for positions held in both quarters
    common = cur_cusips & prev_cusips
    cur_common  = cur_df[cur_df["cusip"].isin(common)].set_index("cusip")
    prev_common = prev_df[prev_df["cusip"].isin(common)].set_index("cusip")

    merged = cur_common[["name", "value", "shares", "sector"]].join(
        prev_common[["value", "shares"]],
        lsuffix="_cur", rsuffix="_prev",
    ) if "sector" in cur_common.columns else cur_common[["name", "value", "shares"]].join(
        prev_common[["value", "shares"]],
        lsuffix="_cur", rsuffix="_prev",
    )

    merged["shares_cur"]  = merged["shares_cur"].fillna(0)
    merged["shares_prev"] = merged["shares_prev"].fillna(0)
    merged["pct_change"]  = (
        (merged["shares_cur"] - merged["shares_prev"])
        / merged["shares_prev"].replace(0, float("nan"))
    )

    resized = merged[merged["pct_change"].abs() >= CHANGE_THRESHOLD].copy()
    resized["direction"] = resized["pct_change"].apply(lambda x: "increased" if x > 0 else "decreased")
    resized = resized.sort_values("pct_change", key=abs, ascending=False)

    return new_positions.reset_index(drop=True), closed_positions.reset_index(drop=True), resized


def format_report(cur_filing, new_pos, closed_pos, resized_pos):
    lines = [
        f"Berkshire Hathaway Portfolio Changes — {cur_filing['report']}",
        f"Filed: {cur_filing['filed']}",
        "=" * 60,
        "",
    ]

    if new_pos.empty and closed_pos.empty and resized_pos.empty:
        lines.append("No significant position changes this quarter.")
        return "\n".join(lines)

    if not new_pos.empty:
        lines.append(f"NEW POSITIONS ({len(new_pos)})")
        lines.append("-" * 40)
        for i, row in new_pos.iterrows():
            sector = f"  [{row['sector']}]" if row.get("sector") else ""
            lines.append(f"  {i + 1}. {row['name']}{sector}")
            lines.append(f"     CUSIP: {row['cusip']}  |  Value: ${row['value']:,.0f}  |  Shares: {row['shares']:,}")
            lines.append(f"     Suggested buy: ${INVESTMENT:,}")
        lines.append("")

    if not closed_pos.empty:
        lines.append(f"CLOSED POSITIONS ({len(closed_pos)})")
        lines.append("-" * 40)
        for i, row in closed_pos.iterrows():
            lines.append(f"  {i + 1}. {row['name']}")
            lines.append(f"     CUSIP: {row['cusip']}  |  Prior value: ${row['value']:,.0f}  |  Prior shares: {row['shares']:,}")
        lines.append("")

    if not resized_pos.empty:
        threshold_pct = int(CHANGE_THRESHOLD * 100)
        lines.append(f"SIGNIFICANT SIZE CHANGES (>{threshold_pct}%)")
        lines.append("-" * 40)
        for cusip, row in resized_pos.iterrows():
            arrow = "▲ INCREASED" if row["direction"] == "increased" else "▼ DECREASED"
            pct   = abs(row["pct_change"]) * 100
            sector = f"  [{row['sector']}]" if row.get("sector") else ""
            lines.append(f"  {arrow} {pct:.1f}%  {row['name']}{sector}")
            lines.append(f"     CUSIP: {cusip}")
            lines.append(f"     Shares: {int(row['shares_prev']):,} → {int(row['shares_cur']):,}")
            lines.append(f"     Value:  ${row['value_prev']:,.0f} → ${row['value_cur']:,.0f}")
        lines.append("")

    return "\n".join(lines)


def load_history():
    if os.path.exists(HISTORY_FILE):
        try:
            with open(HISTORY_FILE) as f:
                return json.load(f)
        except Exception:
            return {"quarters": {}}
    return {"quarters": {}}


def save_history(history):
    with open(HISTORY_FILE, "w") as f:
        json.dump(history, f, indent=2)


def load_last_seen():
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE) as f:
                return json.load(f)
        except Exception:
            return {}
    return {}


def save_last_seen(state):
    with open(STATE_FILE, "w") as f:
        json.dump(state, f)


def send_email(subject, body):
    if not EMAIL_PASS:
        log.warning("BUFFETT_EMAIL_PASS not set — skipping email")
        return
    try:
        msg = MIMEMultipart("alternative")
        msg["Subject"] = subject
        msg["From"]    = EMAIL_FROM
        msg["To"]      = EMAIL_TO
        msg.attach(MIMEText(body, "plain", "utf-8"))
        with smtplib.SMTP("smtp-mail.outlook.com", 587) as s:
            s.starttls()
            s.login(EMAIL_FROM, EMAIL_PASS)
            s.sendmail(EMAIL_FROM, EMAIL_TO, msg.as_string())
        log.info(f"Email sent to {EMAIL_TO}")
    except Exception as e:
        log.error(f"Failed to send email: {e}")


def main():
    log.info("Berkshire Hathaway position tracker starting")

    filings = get_filings()
    if len(filings) < 2:
        log.error(f"Need at least 2 filings, got {len(filings)}")
        return

    cur, prev = filings[0], filings[1]
    log.info(f"Latest quarter : {cur['report']} (filed {cur['filed']})")
    log.info(f"Previous quarter: {prev['report']}")

    last_seen = load_last_seen()
    if last_seen.get("last_acc") == cur["acc"]:
        log.info(f"Already processed this quarter. Last checked: {last_seen.get('checked_at')}")
        return

    history = load_history()

    # Use cached holdings when available to avoid redundant downloads
    def get_or_cache(filing):
        key = filing["report"]
        if key in history["quarters"]:
            log.info(f"Loading {key} from cache")
            return pd.DataFrame(history["quarters"][key]["holdings"])
        log.info(f"Downloading {key} holdings...")
        df = get_holdings(filing["acc"])
        if not df.empty:
            history["quarters"][key] = {
                "acc":      filing["acc"],
                "filed":    filing["filed"],
                "report":   filing["report"],
                "holdings": df[["name", "cusip", "value", "shares"]].to_dict(orient="records"),
            }
        return df

    cur_df  = get_or_cache(cur)
    prev_df = get_or_cache(prev)

    if cur_df.empty or prev_df.empty:
        log.error("Failed to retrieve holdings — aborting")
        return

    log.info(f"Current: {len(cur_df)} positions | Previous: {len(prev_df)} positions")

    log.info("Enriching with sector/market-cap data...")
    cur_df = enrich_with_metadata(cur_df)

    new_pos, closed_pos, resized_pos = detect_changes(cur_df, prev_df)
    log.info(f"New: {len(new_pos)} | Closed: {len(closed_pos)} | Resized: {len(resized_pos)}")

    save_history(history)

    report = format_report(cur, new_pos, closed_pos, resized_pos)
    print(report)

    if not new_pos.empty or not closed_pos.empty or not resized_pos.empty:
        subject = (
            f"Berkshire Portfolio {cur['report']} — "
            f"+{len(new_pos)} new  -{len(closed_pos)} closed  "
            f"{len(resized_pos)} resized"
        )
        send_email(subject, report)

    save_last_seen({"last_acc": cur["acc"], "checked_at": datetime.now().strftime("%Y-%m-%d %H:%M")})
    log.info("Done.")


if __name__ == "__main__":
    main()
