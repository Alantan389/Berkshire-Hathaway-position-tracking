import requests, pandas as pd, xml.etree.ElementTree as ET, re
import smtplib, os, json
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from datetime import datetime

# ── 配置区 ──────────────────────────────────────────
INVESTMENT   = 2000
EMAIL_FROM   = "tanjunwei1@hotmail.com"
EMAIL_TO     = "tanjunwei1@hotmail.com"
EMAIL_PASS   = os.environ.get("BUFFETT_EMAIL_PASS", "")  # 从环境变量读取，不写在代码里
STATE_FILE   = os.path.expanduser("~/buffett_last_seen.json")  # 记录上次状态
# ────────────────────────────────────────────────────

SEC  = "https://www.sec.gov"
DATA = "https://data.sec.gov"
CIK  = "0001067983"
HDR  = {"User-Agent": "BuffettTracker tanjunwei1@hotmail.com", "Accept-Encoding": "gzip, deflate"}

def get_filings():
    data = requests.get(f"{DATA}/submissions/CIK{CIK}.json", headers=HDR, timeout=30).json()
    f, out = data["filings"]["recent"], []
    for i, t in enumerate(f["form"]):
        if t == "13F-HR":
            out.append({"acc": f["accessionNumber"][i], "filed": f["filingDate"][i], "report": f["reportDate"][i]})
            if len(out) == 2:
                break
    return out

def get_holdings(acc):
    cik = CIK.lstrip("0")
    a   = acc.replace("-", "")
    idx_url = f"{SEC}/Archives/edgar/data/{cik}/{a}/{acc}-index.htm"
    resp = requests.get(idx_url, headers=HDR, timeout=30)
    if resp.status_code != 200:
        print(f"  [ERROR] 无法访问 index  状态码: {resp.status_code}")
        return pd.DataFrame()
    xml_filename = None
    matches = re.findall(r'/Archives/edgar/data/\d+/\d+/([^/"\'<>\s]+\.xml)', resp.text)
    for m in matches:
        if "primary" not in m.lower() and "/" not in m:
            xml_filename = m
            break
    if not xml_filename:
        print(f"  [ERROR] 找不到 XML 文件")
        return pd.DataFrame()
    xml_url = f"{SEC}/Archives/edgar/data/{cik}/{a}/{xml_filename}"
    print(f"  [OK] 找到文件: {xml_filename}")
    xml_resp = requests.get(xml_url, headers=HDR, timeout=60)
    if xml_resp.status_code != 200:
        return pd.DataFrame()
    return parse_xml(xml_resp.text)

def parse_xml(xml_text):
    root = ET.fromstring(xml_text)
    rows = []
    for ns in [{"ns": "http://www.sec.gov/edgar/document/thirteenf/informationtable"},
                {"ns": "http://www.sec.gov/edgar/document/thirteenf/informationTable"}]:
        recs = root.findall(".//ns:infoTable", ns)
        if recs:
            for r in recs:
                def t(tag): node = r.find(f"ns:{tag}", ns); return node.text.strip() if node is not None and node.text else None
                def tn(o, i):
                    on = r.find(f"ns:{o}", ns)
                    if on is None: return None
                    inn = on.find(f"ns:{i}", ns)
                    return inn.text.strip() if inn is not None and inn.text else None
                rows.append({"name": t("nameOfIssuer"), "cusip": t("cusip"),
                             "value": int(t("value") or 0)*1000, "shares": int(tn("shrsOrPrnAmt","sshPrnamt") or 0)})
            break
    return pd.DataFrame(rows)

def load_last_seen():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE) as f:
            return json.load(f)
    return {}

def save_last_seen(state):
    with open(STATE_FILE, "w") as f:
        json.dump(state, f)

def send_email(subject, body):
    if not EMAIL_PASS:
        print("[WARNING] 未设置邮件密码，跳过发送。请设置环境变量 BUFFETT_EMAIL_PASS")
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
        print(f"  [OK] 邮件已发送至 {EMAIL_TO}")
    except Exception as e:
        print(f"  [ERROR] 邮件发送失败: {e}")

def main():
    print("=" * 50)
    print("  巴菲特跟单系统")
    print("=" * 50)

    filings = get_filings()
    cur, prev = filings[0], filings[1]
    print(f"最新季度: {cur['report']}  申报日: {cur['filed']}")
    print(f"上一季度: {prev['report']}")

    # 检查是否已经处理过这个季度
    last_seen = load_last_seen()
    if last_seen.get("last_acc") == cur["acc"]:
        print(f"本季度已检查过，无变动。上次检查: {last_seen.get('checked_at', '未知')}")
        return

    print("下载持仓数据中...")
    cur_df  = get_holdings(cur["acc"])
    prev_df = get_holdings(prev["acc"])

    if cur_df.empty or prev_df.empty:
        print("[ERROR] 无法获取持仓数据")
        return

    print(f"最新季度持仓: {len(cur_df)} 只股票  |  上一季度: {len(prev_df)} 只股票")

    new_cusips     = set(cur_df["cusip"].dropna()) - set(prev_df["cusip"].dropna())
    removed_cusips = set(prev_df["cusip"].dropna()) - set(cur_df["cusip"].dropna())

    new     = cur_df[cur_df["cusip"].isin(new_cusips)].sort_values("value", ascending=False)
    removed = prev_df[prev_df["cusip"].isin(removed_cusips)].sort_values("value", ascending=False)

    print("=" * 50)

    lines = [f"巴菲特持仓变动报告 — {cur['report']}", "=" * 50, ""]

    if new.empty and removed.empty:
        msg = "本季度巴菲特持仓无变动"
        print(msg)
        lines.append(msg)
    else:
        if not new.empty:
            print(f"🟢 新建仓位 {len(new)} 个：")
            lines.append(f"【新建仓位 {len(new)} 个】")
            for i, (_, s) in enumerate(new.iterrows(), 1):
                line = f"[{i}] {s['name']}  CUSIP:{s['cusip']}  市值:${s['value']:,.0f}  建议买入:${INVESTMENT:,}"
                print(f"  {line}")
                lines.append(line)
            lines.append("")

        if not removed.empty:
            print(f"🔴 清仓仓位 {len(removed)} 个：")
            lines.append(f"【清仓仓位 {len(removed)} 个】")
            for i, (_, s) in enumerate(removed.iterrows(), 1):
                line = f"[{i}] {s['name']}  CUSIP:{s['cusip']}  原市值:${s['value']:,.0f}"
                print(f"  {line}")
                lines.append(line)

        # 发邮件
        subject = f"巴菲特持仓变动 {cur['report']} — 新增{len(new)}个 清仓{len(removed)}个"
        send_email(subject, "\n".join(lines))

    print("=" * 50)

    # 保存状态
    save_last_seen({"last_acc": cur["acc"], "checked_at": datetime.now().strftime("%Y-%m-%d %H:%M")})

main()
