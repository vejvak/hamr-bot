#!/usr/bin/env python3
"""
HAMR Braník – automatická rezervace badmintonu.

Spouští se v úterý kolem 21:58 (cron / Plánovač úloh). Přihlásí se předem,
počká do 22:00:00 a pak opakovaně zkouší zarezervovat N kurtů na zadaný čas
(výchozí: zítřejší středa 18:00–19:30, 2 kurty).

Jak systém hodiny.hamrsport.cz funguje (zjištěno z jeho stránky):
  * rozpis = tabulka, řádek = den („St 09.12.2026“), sloupec = půlhodina od 07:00
  * buňka <td id="rgI_<řádek>_<sloupec>" prms="<volných>_<zbývající denní limit>">
  * klik na buňku otevře okno s výběrem „Čas do“ (select …ddlTimeTo)
    a tlačítkem „Dokončit“ (input …btReserve); kurt přiděluje systém
  * 1 rezervace = 1 kurt; denní limit 8 půlhodin

Použití:
  python hamr_bot.py                 # ostrý běh podle .env
  python hamr_bot.py --now           # nečeká na 22:00, zkusí hned
  python hamr_bot.py --dry-run --now --date 2026-12-14 --from 07:00 --to 08:30
                                     # test: projde vše, ale NEklikne „Dokončit“
"""

import argparse
import datetime as dt
import json
import os
import sys
import time
import urllib.request
from pathlib import Path
from zoneinfo import ZoneInfo

from playwright.sync_api import TimeoutError as PWTimeout
from playwright.sync_api import sync_playwright

BASE = "https://hodiny.hamrsport.cz"
TZ = ZoneInfo("Europe/Prague")
HERE = Path(__file__).resolve().parent

LOCALITY_BRANIK = "171"
SPORT_BADMINTON = "140"

SEL_USER = "#ctl00_userNavRight_tbLoginUserName"
SEL_PASS = "#ctl00_userNavRight_tbLoginPassword"
SEL_LOGIN = "#ctl00_userNavRight_btLogin"
SEL_LOCALITY = "#ctl00_workspace_ddlLocality"
SEL_SPORT = "#ctl00_workspace_ddlSport"
SEL_TIME_TO = 'select[id$="ddlTimeTo"]'
SEL_RESERVE = 'input[id$="btReserve"]'
SEL_POPUP = "#ctl00_workspace_dpWindow_mpDynamicPopup_pnlModalPopup"
SEL_POPUP_CLOSE = "#ctl00_workspace_dpWindow_mpDynamicPopup_btClose"

GRID_START_MIN = 7 * 60  # první sloupec = 07:00


# ---------------------------------------------------------------- pomocné

def load_env(path: Path) -> None:
    """Jednoduché načtení .env (KEY=VALUE), bez další závislosti."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


LOG_FILE = HERE / "hamr_bot.log"


def log(msg: str) -> None:
    line = f"{dt.datetime.now(TZ):%Y-%m-%d %H:%M:%S.%f}"[:-3] + f"  {msg}"
    print(line, flush=True)
    with LOG_FILE.open("a", encoding="utf-8") as f:
        f.write(line + "\n")


def notify(title: str, body: str) -> None:
    """Volitelná push notifikace přes ntfy.sh (aplikace ntfy v telefonu)."""
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    if not topic:
        return
    try:
        req = urllib.request.Request(
            f"https://ntfy.sh/{topic}",
            data=body.encode("utf-8"),
            headers={"Title": title.encode("utf-8").decode("latin-1", "ignore")},
            method="POST",
        )
        urllib.request.urlopen(req, timeout=10)
    except Exception as e:  # notifikace nesmí shodit bota
        log(f"Notifikace se nepovedla: {e}")


def hhmm_to_min(s: str) -> int:
    h, m = s.split(":")
    return int(h) * 60 + int(m)


def col_for(time_str: str) -> int:
    return (hhmm_to_min(time_str) - GRID_START_MIN) // 30


# ---------------------------------------------------------------- web

def wait_postback(page) -> None:
    try:
        page.wait_for_load_state("networkidle", timeout=15000)
    except PWTimeout:
        pass


def login(page, user: str, password: str) -> None:
    page.goto(f"{BASE}/Login.aspx", wait_until="domcontentloaded")
    if page.locator(SEL_USER).count() == 0:
        log("Už přihlášen.")
        return
    page.fill(SEL_USER, user)
    page.fill(SEL_PASS, password)
    page.click(SEL_LOGIN)
    wait_postback(page)
    if page.locator(SEL_USER).count() > 0:
        raise RuntimeError("Přihlášení se nepovedlo – zkontroluj HAMR_USER/HAMR_PASS v .env")
    log("Přihlášení OK.")


def open_grid(page) -> None:
    """Zajistí, že je zobrazen rozpis Braník / Badminton."""
    if "Default.aspx" not in page.url:
        page.goto(f"{BASE}/Default.aspx", wait_until="domcontentloaded")
    if page.locator(SEL_LOCALITY).input_value() != LOCALITY_BRANIK:
        page.select_option(SEL_LOCALITY, LOCALITY_BRANIK)
        wait_postback(page)
    if page.locator(SEL_SPORT).count() and page.locator(SEL_SPORT).input_value() != SPORT_BADMINTON:
        page.select_option(SEL_SPORT, SPORT_BADMINTON)
        wait_postback(page)
    page.wait_for_selector("tr.rg-row", timeout=15000)


def reload_grid(page) -> None:
    page.goto(f"{BASE}/Default.aspx", wait_until="domcontentloaded")
    if page.locator(SEL_USER).count() > 0:  # session vypršela -> znovu přihlásit
        log("Session vypršela, přihlašuji znovu.")
        login(page, os.environ["HAMR_USER"], os.environ["HAMR_PASS"])
    open_grid(page)


def read_day(page, date: dt.date):
    """Vrátí (row_index, [(cell_id, free, limit), ...]) pro daný den, nebo None."""
    label = date.strftime("%d.%m.%Y")
    return page.evaluate(
        """(label) => {
            for (const r of document.querySelectorAll('tr.rg-row')) {
                const first = r.firstElementChild;
                if (!first || !first.textContent.includes(label)) continue;
                const cells = [...r.querySelectorAll('td.rg-item')].map(c => {
                    const [free, lim] = (c.getAttribute('prms') || '0_0').split('_').map(Number);
                    return [c.id, free, lim];
                });
                return cells;
            }
            return null;
        }""",
        label,
    )


def try_book_one(page, date: dt.date, t_from: str, t_to: str, dry_run: bool) -> str:
    """Pokusí se vytvořit 1 rezervaci (= 1 kurt). Vrací 'ok' | 'full' | 'limit' | 'error'."""
    cells = read_day(page, date)
    if not cells:
        log(f"Den {date} v rozpisu není (zatím neotevřen?).")
        return "full"

    c0, c1 = col_for(t_from), col_for(t_to)
    slots = cells[c0:c1]
    free = min(s[1] for s in slots)
    limit = min(s[2] for s in slots)
    log(f"Volné kurty {t_from}–{t_to}: {[s[1] for s in slots]} (min {free}), zbývající denní limit {limit}")
    if free <= 0:
        return "full"
    if limit < len(slots):
        return "limit"

    cell_id = slots[0][0]
    page.click(f"#{cell_id}")
    try:
        page.wait_for_selector(SEL_TIME_TO, state="visible", timeout=15000)
    except PWTimeout:
        log("Rezervační okno se neotevřelo.")
        return "error"

    try:
        page.select_option(SEL_TIME_TO, label=t_to, timeout=5000)
    except Exception:
        log(f"V okně nejde vybrat konec {t_to} – souvislé volno už není. Zavírám okno.")
        close_popup(page)
        return "full"
    # změna „Čas do“ odešle stránku na server – počkat, až okno ukáže správný počet půlhodin
    try:
        page.wait_for_function(
            r"""([sel, n]) => { const p = document.querySelector(sel);
                 const m = p && p.innerText.match(/Rezervací:\s*(\d+)/);
                 return !!m && Number(m[1]) === n; }""",
            arg=[SEL_POPUP, len(slots)], timeout=30000)
    except PWTimeout:
        log("Okno se po změně času nepřepočítalo – zkusím znovu.")
        close_popup(page)
        return "error"
    popup_text = page.locator(SEL_POPUP).inner_text()

    summary = " | ".join(l.strip() for l in popup_text.splitlines()
                         if l.strip().startswith(("Datum:", "Čas od:", "Rezervací:")))
    if dry_run:
        log("DRY-RUN: okno vyplněno, „Dokončit“ NEklikám. " + summary)
        close_popup(page)
        return "ok"

    log("Klikám „Dokončit“: " + summary)
    page.click(SEL_RESERVE)
    # server rezervaci zpracovává 5–20 s; okno se po dokončení samo zavře – NEopouštět stránku dřív
    try:
        page.wait_for_selector(SEL_POPUP, state="hidden", timeout=90000)
    except PWTimeout:
        log("Okno se ani po 90 s nezavřelo.")
    wait_postback(page)

    # Ověření: denní limit u buněk musí klesnout o počet půlhodin
    reload_grid(page)
    after = read_day(page, date) or []
    new_limit = min(s[2] for s in after[c0:c1]) if after else limit
    if new_limit <= limit - len(slots):
        log(f"Rezervace vytvořena (limit {limit} → {new_limit}).")
        return "ok"

    log(f"Rezervace se nepovedla (limit {limit} → {new_limit}).")
    close_popup(page)
    return "error"


def close_popup(page) -> None:
    """Zavře případně otevřené okno, aby neblokovalo další kliknutí."""
    try:
        if page.locator(SEL_POPUP).is_visible() and page.locator(SEL_POPUP_CLOSE).count():
            page.click(SEL_POPUP_CLOSE, timeout=5000)
            wait_postback(page)
    except Exception:
        pass


# ---------------------------------------------------------------- rušení

SEL_NAV_RES = "#ctl00_mainNav_UserNav_lbReservations"
SEL_TAB_RES = '[id$="tabCustomerDetail_tabReservations_tab"], [id="__tab_ctl00_workspace_dpWindow_mpDynamicPopup_ctl01_dpcf_popupforms_customerdetail_ascx_tabCustomerDetail_tabReservations"]'
SEL_RES_FUTURE = 'input[id$="rblReservationHistory_1"]'
SEL_RES_PANEL = '[id$="tabReservations_pnlReservations"]'
CANCEL_WORDS = r"zru|storn|odstr|smaz|remove|delete|cancel"


def open_my_reservations(page) -> None:
    page.goto(f"{BASE}/Default.aspx", wait_until="domcontentloaded")
    page.click(SEL_NAV_RES)
    wait_postback(page)
    tab = page.locator(SEL_TAB_RES).first
    if tab.count():
        tab.click()
    fut = page.locator(SEL_RES_FUTURE)
    if fut.count() and not fut.is_checked():
        fut.check()
        wait_postback(page)


def cancel_one(page, date: dt.date, t_from: str, dry_run: bool) -> bool:
    """Zruší jednu rezervaci daného dne začínající v t_from. True = povedlo se (ověřeno)."""
    label = date.strftime("%d.%m.%Y")
    reload_grid(page)
    before = read_day(page, date) or []
    c0 = col_for(t_from)
    lim_before = before[c0][2] if before else None

    open_my_reservations(page)
    panel = page.locator(SEL_RES_PANEL)
    html = panel.inner_html() if panel.count() else page.content()
    (HERE / "rezervace_dump.html").write_text(html, encoding="utf-8")  # pro ladění

    # najdi řádek s datem a časem a v něm ovládací prvek pro zrušení
    tfrom_short = t_from.lstrip("0") if not t_from.startswith("00") else t_from  # "07:00" -> "7:00"
    handle = page.evaluate_handle(
        """([label, tfrom, words]) => {
            const re = new RegExp(words, 'i');
            const rows = [...document.querySelectorAll('[id$="tabReservations_pnlReservations"] tr')]
                .filter(r => r.innerText.includes(label) &&
                             r.innerText.split(/\\s+/).includes(tfrom));
            for (const r of rows) {
                const exact = r.querySelector('input[id$="ibCancelRes"]');
                if (exact) return exact;
                const els = [...r.querySelectorAll('a, input, button, img')];
                const el = els.find(e => re.test([e.id, e.title, e.alt, e.value].join(' ')));
                if (el) return el;
            }
            return null;
        }""",
        [label, tfrom_short, CANCEL_WORDS],
    )
    el = handle.as_element()
    if not el:
        log(f"Rezervaci {label} {t_from} v seznamu nevidím nebo nenašel tlačítko pro zrušení "
            f"(uloženo do rezervace_dump.html).")
        return False
    if dry_run:
        log(f"DRY-RUN: našel jsem tlačítko pro zrušení {label} {t_from}, neklikám.")
        return True

    # klik -> server (po pár s) pošle dotaz „Opravdu si přejete rezervaci zrušit?“ -> handler ho
    # potvrdí -> server rezervaci zruší a obnoví seznam. Stránku NEopouštět, dokud řádek nezmizí.
    seen = DIALOGS["n"]
    el.click()
    t0 = time.monotonic()
    while DIALOGS["n"] == seen and time.monotonic() - t0 < 45:
        page.wait_for_timeout(250)
    if DIALOGS["n"] == seen:
        log("Potvrzovací dotaz nepřišel.")
    try:
        page.wait_for_function(
            r"""([label, tfrom]) => {
                const rows = [...document.querySelectorAll('[id$="tabReservations_pnlReservations"] tr')]
                    .filter(r => r.innerText.includes(label) && r.innerText.split(/\s+/).includes(tfrom));
                return rows.length === 0 || rows.every(r => !r.querySelector('input[id$="ibCancelRes"]'));
            }""",
            arg=[label, tfrom_short], timeout=60000)
    except PWTimeout:
        log("Rezervace ze seznamu nezmizela ani po 60 s.")
    wait_postback(page)

    reload_grid(page)
    after = read_day(page, date) or []
    lim_after = after[c0][2] if after else None
    ok = lim_before is not None and lim_after is not None and lim_after > lim_before
    log(f"Zrušení {label} {t_from}: {'OK' if ok else 'NEOVĚŘENO'} (limit {lim_before} → {lim_after})")
    return ok


# ---------------------------------------------------------------- WhatsApp

DAYS_CZ = ["pondělí", "úterý", "středu", "čtvrtek", "pátek", "sobotu", "neděli"]


def wa(*args: str) -> str:
    """Zavolá node wa.js …; vrací stdout. Chyby jen zaloguje."""
    import subprocess
    if not os.environ.get("WA_GROUP"):
        return ""
    try:
        r = subprocess.run(["node", str(HERE / "wa.js"), *args], cwd=HERE,
                           capture_output=True, text=True, timeout=600)
        if r.returncode != 0:
            log(f"WhatsApp chyba: {r.stderr.strip()[:500]}")
        return r.stdout.strip()
    except Exception as e:
        log(f"WhatsApp chyba: {e!r}")
        return ""


def poll_question(date: dt.date) -> str:
    t_from = os.environ.get("TIME_FROM", "18:00")
    return f"🏸 Badminton HAMR Braník – středa {date.day}.{date.month}. od {t_from}. Jdeš?"


def plan_for(yes: int):
    """(počet kurtů, konec) podle počtu ANO. Pravidla lze změnit v .env (PLAN_x=kurty@konec)."""
    full_end = os.environ.get("TIME_TO", "19:30")
    short_end = os.environ.get("TIME_TO_SHORT", "19:00")
    if yes >= 5:
        return 2, full_end
    if yes == 4:
        return 2, short_end
    if yes == 3:
        return 1, full_end
    if yes == 2:
        return 1, short_end
    return 0, None


def courts_word(n: int) -> str:
    return {0: "žádný kurt", 1: "1 kurt", 2: "2 kurty"}.get(n, f"{n} kurty")


# ---------------------------------------------------------------- režimy

DAY_SEEN = False  # byl cílový den v rozpisu vůbec otevřený?
DIALOGS = {"n": 0}  # počet potvrzených dialogů prohlížeče

def connect_retry(page, user, password, max_seconds: float) -> None:
    """Přihlášení + rozpis; při výpadku serveru opakuje (max_seconds)."""
    end = time.monotonic() + max_seconds
    while True:
        try:
            login(page, user, password)
            open_grid(page)
            return
        except Exception as e:
            if time.monotonic() > end:
                raise
            log(f"Server neodpovídá ({type(e).__name__}) – zkusím se přihlásit znovu za 5 s.")
            time.sleep(5)


def run_book(page, date, t_from, t_to, courts, dry_run, wait_release: bool) -> int:
    release = os.environ.get("RELEASE_TIME", "22:00:00")
    retry_minutes = float(os.environ.get("RETRY_MINUTES", "15"))
    poll_seconds = float(os.environ.get("POLL_SECONDS", "3"))
    user, password = os.environ["HAMR_USER"], os.environ["HAMR_PASS"]

    if wait_release:
        h, m, s = (int(x) for x in release.split(":"))
        now = dt.datetime.now(TZ)
        t_release = now.replace(hour=h, minute=m, second=s, microsecond=0)
        wait = (t_release - now).total_seconds()
        if wait > 90:
            log(f"Čekám {wait - 90:.0f} s, pak se přihlásím (uvolnění v {release}) …")
            time.sleep(wait - 90)
        connect_retry(page, user, password, 60)
        if (t_release - dt.datetime.now(TZ)).total_seconds() > 25:
            time.sleep((t_release - dt.datetime.now(TZ)).total_seconds() - 20)
            try:
                reload_grid(page)
            except Exception as e:
                log(f"Obnovení před 22:00 selhalo ({type(e).__name__}) – pokračuji.")
        while dt.datetime.now(TZ) < t_release:
            time.sleep(0.05)
    else:
        connect_retry(page, user, password, retry_minutes * 60)

    # Kolik kurtů už máme, se před KAŽDÝM pokusem čte z HAMRu (denní limit), takže
    # i když se rezervace dokončí až po vypršení čekání, bot nikdy nezarezervuje víc.
    slots_len = col_for(t_to) - col_for(t_from)
    daily = int(os.environ.get("DAILY_LIMIT", "8"))

    def have_now():
        row = read_day(page, date) or []
        return ((daily - row[col_for(t_from)][2]) // slots_len) if row else 0

    try:
        already = have_now()
    except Exception:
        already = 0
    if already >= courts:
        log(f"Na {date} už je zarezervováno {already} kurt(y) – nic nedělám.")
        return -1

    global DAY_SEEN
    deadline = time.monotonic() + retry_minutes * 60
    first = True
    have = already
    dry_done = 0
    while time.monotonic() < deadline:
        try:
            if not first:
                reload_grid(page)
            first = False
            have = have_now()
            if have >= courts or dry_done:
                break
            row = read_day(page, date)
            if row and any(c[1] > 0 for c in row):  # den je otevřený (někde volno)
                DAY_SEEN = True
            res = try_book_one(page, date, t_from, t_to, dry_run)
            if res == "ok":
                if dry_run:
                    dry_done = 1
                log(f"Hotovo – kontroluji počet kurtů…")
                continue
            if res == "limit":
                log("Denní limit rezervací vyčerpán – končím.")
                break
        except Exception as e:  # výpadek / pomalý server -> zkusit znovu
            log(f"Chyba při pokusu ({type(e).__name__}: {str(e)[:150]}) – zkouším znovu.")
            close_popup(page)
        time.sleep(poll_seconds)
    try:
        have = have_now() if not dry_run else dry_done
    except Exception:
        pass
    return have if not dry_run else dry_done


def run_evaluate(page, date, dry_run) -> None:
    """Úterý 17:00: přečte anketu a upraví rezervace (2 × 1,5 h jsou výchozí stav)."""
    t_from = os.environ.get("TIME_FROM", "18:00")
    full_end = os.environ.get("TIME_TO", "19:30")
    have = int(os.environ.get("COURTS", "2"))

    out = wa("votes", poll_question(date))
    try:
        votes = json.loads(out.splitlines()[-1])
    except Exception:
        log(f"Nepodařilo se přečíst anketu (výstup: {out!r}) – rezervace nechávám beze změny.")
        wa("send", "⚠️ Bot nedokázal přečíst anketu, rezervace zůstávají "
                   f"{courts_word(have)} {t_from}–{full_end}. Případně upravte ručně do 18:00.")
        return

    yes = votes["yes"]
    want_courts, want_end = plan_for(yes)
    log(f"Anketa: ANO {yes} ({', '.join(votes['yesNames'])}), NE {votes['no']} "
        f"→ plán: {want_courts} kurt(y) do {want_end}")

    login(page, os.environ["HAMR_USER"], os.environ["HAMR_PASS"])
    open_grid(page)
    # kolik kurtů na ten den skutečně máme: (denní limit − zbývající) / délka rezervace
    cells = read_day(page, date) or []
    if cells:
        used = int(os.environ.get("DAILY_LIMIT", "8")) - cells[col_for(t_from)][2]
        have = used // (col_for(full_end) - col_for(t_from))
    log(f"Aktuálně zarezervováno: {have} kurt(y)")
    if have == 0:
        wa("send", f"🏸 Středa {date.day}.{date.month}.: ANO {yes}, ale v HAMRu nemáme žádnou "
                   f"rezervaci (v úterý se nepodařilo zarezervovat).")
        return
    want_courts = min(want_courts, have)

    problems = []
    # 1) zrušit přebytečné kurty
    to_cancel = have - want_courts
    for _ in range(max(0, to_cancel)):
        if not cancel_one(page, date, t_from, dry_run):
            problems.append("zrušení kurtu")
    remaining = want_courts if to_cancel >= 0 else have
    # 2) zkrátit zbývající kurty (zrušit 1,5 h a hned zarezervovat 1 h)
    if want_end and want_end != full_end:
        for _ in range(remaining):
            if cancel_one(page, date, t_from, dry_run):
                if dry_run or try_book_one(page, date, t_from, want_end, dry_run) == "ok":
                    continue
                problems.append(f"nová rezervace {t_from}–{want_end}")
            else:
                problems.append("zkrácení kurtu")

    names = ", ".join(votes["yesNames"]) or "nikdo"
    if want_courts == 0:
        msg = (f"🏸 Středa {date.day}.{date.month}.: ANO jen {yes} ({names}) → hraní se ruší, "
               f"kurty jsou zrušené.")
    else:
        msg = (f"🏸 Středa {date.day}.{date.month}.: ANO {yes} ({names}) → máme "
               f"{courts_word(want_courts)} {t_from}–{want_end}. Uvidíme se!")
    if problems:
        msg += ("\n⚠️ Něco se nepovedlo (" + ", ".join(problems) +
                ") – prosím zkontrolujte/zrušte ručně v HAMRu do 18:00 (tel. 244 462 470).")
    if dry_run:
        msg = "[TEST] " + msg
    wa("send", msg)
    log(msg)


def main() -> int:
    load_env(HERE / ".env")

    ap = argparse.ArgumentParser(description="HAMR Braník – rezervace badmintonu")
    ap.add_argument("mode", nargs="?", default="book", choices=["book", "poll", "evaluate", "cancel"],
                    help="book = rezervace (Út 22:00), poll = anketa (Po 8:00), "
                         "evaluate = vyhodnocení ankety (Út 17:00)")
    ap.add_argument("--date", help="Cílová středa YYYY-MM-DD (jinak se dopočítá)")
    ap.add_argument("--from", dest="t_from", default=os.environ.get("TIME_FROM", "18:00"))
    ap.add_argument("--to", dest="t_to", default=os.environ.get("TIME_TO", "19:30"))
    ap.add_argument("--courts", type=int, default=int(os.environ.get("COURTS", "2")))
    ap.add_argument("--now", action="store_true", help="Nečekat na čas uvolnění / uzávěrky")
    ap.add_argument("--dry-run", action="store_true", help="Nic nerezervovat ani nerušit")
    ap.add_argument("--headed", action="store_true", help="Zobrazit okno prohlížeče")
    args = ap.parse_args()

    today = dt.datetime.now(TZ).date()
    if args.date:
        date = dt.date.fromisoformat(args.date)
    elif args.mode == "book":
        # první středa, která je aspoň MIN_DAYS_AHEAD (14) dní dopředu
        # (Út -> St za 15 dní, St -> St za 14 dní: oba běhy míří na stejnou středu)
        date = today + dt.timedelta(days=int(os.environ.get("MIN_DAYS_AHEAD", "14")))
        while date.weekday() != 2:
            date += dt.timedelta(days=1)
    else:  # nejbližší středa (Po → +2, Út → +1)
        date = today + dt.timedelta(days=(2 - today.weekday()) % 7)

    log(f"=== {args.mode}: {date} {args.t_from}–{args.t_to}{' (DRY-RUN)' if args.dry_run else ''} ===")

    if args.mode == "poll":
        if not args.now:  # GitHub startuje dřív (UTC/letní čas), počkat na 8:00
            h, m = (int(x) for x in os.environ.get("POLL_OPEN", "08:00").split(":"))
            t_open = dt.datetime.now(TZ).replace(hour=h, minute=m, second=0, microsecond=0)
            wait = (t_open - dt.datetime.now(TZ)).total_seconds()
            if wait > 0:
                time.sleep(wait)
        q = poll_question(date)
        wa("poll", q)
        log(f"Anketa: {q}")
        return 0

    if not os.environ.get("HAMR_USER") or not os.environ.get("HAMR_PASS"):
        print("Chybí HAMR_USER / HAMR_PASS", file=sys.stderr)
        return 2

    if args.mode == "evaluate" and not args.now:
        close = os.environ.get("POLL_CLOSE", "17:00")
        h, m = (int(x) for x in close.split(":"))
        t_close = dt.datetime.now(TZ).replace(hour=h, minute=m, second=0, microsecond=0)
        wait = (t_close - dt.datetime.now(TZ)).total_seconds()
        if wait > 0:
            log(f"Čekám do uzávěrky ankety {close} …")
            time.sleep(wait)

    rc = 0
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=not args.headed)
        page = browser.new_page(locale="cs-CZ", timezone_id="Europe/Prague")
        page.set_default_timeout(45000)
        page.set_default_navigation_timeout(60000)
        def on_dialog(d):
            log(f"Dialog: {d.message}")
            DIALOGS["n"] += 1
            d.accept()
        page.on("dialog", on_dialog)
        try:
            if args.mode == "book":
                booked = run_book(page, date, args.t_from, args.t_to, args.courts,
                                  args.dry_run, wait_release=not args.now)
                if booked == -1:  # už zarezervováno dřív
                    return 0
                if booked == 0 and not DAY_SEEN:
                    log(f"Den {date} se ještě neotevřel – zkusí to další plánovaný běh.")
                    return 0
                summary = (f"{date:%d.%m.%Y} {args.t_from}–{args.t_to}: "
                           f"zarezervováno {booked}/{args.courts} kurtů")
                if args.dry_run:
                    summary = "[TEST] " + summary
                log("=== " + summary + " ===")
                notify("HAMR badminton", summary)
                if booked:
                    wa("send", f"✅ Zarezervováno: {courts_word(booked)} na středu "
                               f"{date.day}.{date.month}. {args.t_from}–{args.t_to}. "
                               f"Anketa přijde v pondělí před hraním."
                               + (" [TEST]" if args.dry_run else ""))
                else:
                    wa("send", f"❌ Na středu {date.day}.{date.month}. {args.t_from}–{args.t_to} "
                               f"se nepodařilo nic zarezervovat (obsazeno).")
                rc = 0 if booked >= args.courts else 1
            elif args.mode == "cancel":
                login(page, os.environ["HAMR_USER"], os.environ["HAMR_PASS"])
                open_grid(page)
                done = sum(1 for _ in range(args.courts) if cancel_one(page, date, args.t_from, args.dry_run))
                summary = f"Zrušeno {done}/{args.courts}: {date:%d.%m.%Y} od {args.t_from}"
                if args.dry_run:
                    summary = "[TEST] " + summary
                log("=== " + summary + " ===")
                notify("HAMR badminton", summary)
                rc = 0 if done == args.courts else 1
            else:
                run_evaluate(page, date, args.dry_run)
        except Exception as e:
            log(f"CHYBA: {e!r}")
            try:
                page.screenshot(path=str(HERE / "chyba.png"), full_page=True)
            except Exception:
                pass
            wa("send", f"⚠️ Bot ({args.mode}) narazil na chybu: {e}. Zkontrolujte rezervace ručně.")
            rc = 1
        finally:
            browser.close()
    return rc


if __name__ == "__main__":
    sys.exit(main())
