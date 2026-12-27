"""Real power bills: read the figures out of a PDF and compare them with what this app worked out.

Everything happens on this machine, in memory. Neither the PDF nor its figures are stored. Retailers all lay bills out
differently, so a line is only accepted when its own sums work (quantity x rate = amount), and the person checks the
figures before they are compared.
"""
import datetime as dt
import re
import subprocess

MAX_PDF = 15 * 1024 * 1024
MONTHS = {m: i + 1 for i, m in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split())}
DATE = (r"(\d{1,2})(?:st|nd|rd|th)?[ \-/.]{1,2}(\d{1,2}|jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|"
        r"aug(?:ust)?|sept?(?:ember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)[ \-/.,]{1,2}(\d{4}|\d{2})\b")
RANGE = re.compile(DATE + r"\s*(?:to|until|through|-|–|—)\s*" + DATE, re.I)
ANY_DATE = re.compile(DATE, re.I)
SHORT_DATE = re.compile(r"\b\d{1,2} (?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\b", re.I)
CLOCK = re.compile(r"\b\d{1,2}(?:[:.]\d{2})?\s?(?:am|pm)\b|\b\d{1,2}:\d{2}\b|\b\d{1,2}\s?-\s?\d{1,2}\s?(?:am|pm)\b", re.I)
NUM = re.compile(r"(?P<pre>\bcr\s*)?(?P<neg>[-–−]\s?)?(?P<cur>\$)?\s?(?P<neg2>[-–−])?(?P<n>\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?|\.\d+)"
                 r"\s?(?P<unit>kwh|c/kwh|c\b|¢|cents?|days?|%)?(?P<cr>\s?cr\b)?", re.I)
FEED = re.compile(r"feed.?in|\bexport|\bfit\b|buy.?back|solar(?!\s*(?:sponge|soak|saver|usage|consumption|charge))|sold to", re.I)
SUPPLY = re.compile(r"suppl|service (?:to property|charge|fee)|daily (?:charge|fee)|fixed charge", re.I)
USAGE = re.compile(r"usage|peak|shoulder|consum|anytime|general|controlled|\bev\b|free|night|step|block|tariff|energy|sponge|soak|"
                   r"import|electricity|overnight|day ?time|evening|first|next|remaining|balance", re.I)
SKIP = re.compile(r"average|last (?:bill|year)|same time|previous|compare|greenhouse|\bco2|tonnes|meter (?:no|num|read)|estimated cost", re.I)
CHARGES = (r"total (?:new|current) charges", r"(?:new|current) charges(?! and)", r"total (?:for )?this (?:bill|invoice|period)",
           r"total charges", r"charges (?:for )?this (?:bill|period)", r"total electricity(?: charges)?", r"(?:bill|invoice) total")
DUE = (r"total (?:amount )?due", r"amount (?:due|payable)", r"please pay", r"balance due", r"(?:account |closing )balance")
CHANGE = re.compile(r"(?:prices?|rates?|tariffs?|charges|feed-in)\b[^.]{0,80}\b(?:chang|increas|decreas|going up|updat|reduc)\w*|"
                    r"\b(?:chang|increas|decreas|updat|reduc)\w*[^.]{0,60}\b(?:prices?|rates?|tariffs?|charges)\b", re.I)


class BillError(ValueError):
    pass


def pdf_text(data):
    if not data:
        raise BillError("No file arrived. Choose the bill again.")
    if len(data) > MAX_PDF:
        raise BillError("That file is over 15 MB. Use the PDF your power company sent.")
    if b"%PDF" not in data[:1024]:
        raise BillError("That isn't a PDF. Use the PDF your power company sent, or type the figures in.")
    try:
        r = subprocess.run(["pdftotext", "-layout", "-enc", "UTF-8", "-l", "20", "-", "-"], input=data, capture_output=True, timeout=30)
    except subprocess.TimeoutExpired:
        raise BillError("That PDF took too long to read. Type the figures in instead.")
    except FileNotFoundError:
        raise BillError("The PDF reader is missing from this app. Type the figures in instead.")
    if r.returncode:
        locked = b"assword" in r.stderr
        raise BillError("That PDF has a password on it. Type the figures in instead." if locked
                        else "That PDF couldn't be opened. Type the figures in instead.")
    text = r.stdout.decode("utf-8", "replace")
    if len(re.findall(r"\w", text)) < 60:
        raise BillError("That PDF is a picture with no text in it, so it can't be read. Use the PDF from your power company's "
                        "email or website, or type the figures in.")
    return text


def to_date(d, m, y):
    m = int(m) if m.isdigit() else MONTHS[m[:3].lower()]
    y = int(y) + (2000 if len(y) == 2 else 0)
    try:
        return dt.date(y, m, int(d))
    except ValueError:
        return None


def find_period(text):
    """The billing period: a date range of a sensible length, best when it sits beside words like 'billing period'."""
    best = {}
    for m in RANGE.finditer(text):
        a, b = to_date(*m.group(1, 2, 3)), to_date(*m.group(4, 5, 6))
        if not a or not b or not 5 <= (b - a).days <= 125:
            continue
        near = text[max(0, m.start() - 160):m.start()].lower()
        named = bool(re.search(r"(?:bill(?:ing)?|supply|invoice|charge)[ a-z]{0,12}period|period", near))
        best[(a, b)] = best.get((a, b), 0) + (5 if named else 1)
    if best:
        return max(best, key=lambda k: (best[k], (k[1] - k[0]).days))
    m = re.search(r"\bfrom\W{0,20}" + DATE + r"[\s\S]{0,80}?\bto\W{0,20}" + DATE, text, re.I)
    if m:
        a, b = to_date(*m.group(1, 2, 3)), to_date(*m.group(4, 5, 6))
        if a and b and 5 <= (b - a).days <= 125:
            return a, b
    return None, None


def numbers(line):
    out = []
    for m in NUM.finditer(line):
        v = float(m["n"].replace(",", ""))
        unit = (m["unit"] or "").lower()
        out.append({"v": v, "unit": unit, "cur": bool(m["cur"]), "neg": bool(m["pre"] or m["neg"] or m["neg2"] or m["cr"]),
                    "dp": len(m["n"].split(".")[1]) if "." in m["n"] else 0, "at": m.start()})
    return [n for n in out if n["unit"] != "%"]


def triple(nums, days=False):
    """Find quantity, rate and amount on one line by their sums. Returns (quantity, rate in cents, amount, negative)."""
    best = None
    for a in nums:  # the amount, always dollars with two decimals
        if a["dp"] != 2 or a["unit"]:
            continue
        for q in nums:
            if q is a or q["cur"] or q["unit"] not in (("", "days", "day") if days else ("", "kwh")):
                continue
            if days and (q["dp"] or not 1 <= q["v"] <= 125):
                continue
            for r in nums:
                if r is a or r is q or r["unit"] in ("kwh", "day", "days"):
                    continue
                cents = r["unit"] in ("c", "¢", "cent", "cents", "c/kwh")
                for rate in ([r["v"]] if cents else [r["v"] * 100] if r["cur"] else [r["v"] * 100, r["v"]]):
                    if not (20 <= rate <= 500 if days else 0 <= rate <= 150):
                        continue
                    off = abs(q["v"] * rate / 100 - a["v"])
                    # rounding of the printed quantity and rate can move the amount this much, and no more
                    slack = 0.011 + q["v"] * 0.5 * 10 ** -r["dp"] / (100 if rate == r["v"] else 1) + rate / 100 * 0.5 * 10 ** -q["dp"]
                    if off > min(slack, 0.03 + a["v"] * 0.02):
                        continue
                    if rate == 0 and (a["v"] or not q["v"]):
                        continue
                    score = (q["unit"] != "", q["at"] < r["at"] < a["at"], q["v"], -off)
                    if best is None or score > best[0]:
                        best = (score, (q["v"], round(rate, 4), a["v"], a["neg"]))
    return best and best[1]


def tidy(name):
    return re.sub(r"\s+", " ", re.sub(r"[^\w /&()+'-]", " ", name)).strip(" -/()")[:60]


MONEY = re.compile(r"(?P<pre>\bcr\s*)?(?P<neg>[-–−]\s?)?\$\s?(?P<neg2>[-–−])?(?P<n>[\d,]+\.\d\d)(?P<cr>\s?(?:cr\b|credit))?", re.I)


def money_after(patterns, text, gst=False):
    """The dollar amount that follows one of these labels on its line, first label first. Credits come back negative.
    "Total for this bill includes GST $5.00 ... $55.00" gives 55.00, unless it is the GST being looked for."""
    for p in patterns:
        for lab in re.finditer(p + r"(?P<rest>[^\n]*)", text, re.I):
            for m in MONEY.finditer(lab["rest"]):
                if not gst and re.search(r"\bgst\b[^$]{0,20}$", lab["rest"][:m.start()], re.I):
                    continue
                v = float(m["n"].replace(",", ""))
                return -v if m["pre"] or m["neg"] or m["neg2"] or m["cr"] else v
    return None


def meter_row(nums):
    """The kWh on one row of a meter table: its last figure, checked as reading x multiplier."""
    v = [n["v"] for n in nums if not n["cur"]]
    return v[-1] if len(v) >= 3 and v[-1] and abs(v[-3] * v[-2] - v[-1]) <= 0.02 else None


def parse(text):
    start, end = find_period(text)
    usage, feedin, supply = [], [], None
    seen = set()
    label, in_meter, meter = "", False, []
    for raw in text.splitlines():
        line = SHORT_DATE.sub(" ", CLOCK.sub(lambda m: " " * len(m[0]), ANY_DATE.sub(" ", raw)))
        words = tidy(re.split(r"\s{3,}|\$|\d[\d,.]*\s*(?:kwh|days?)\b|\d+\.\d", line.strip(), flags=re.I)[0])
        if re.search(r"\bmeter\b", line, re.I) and re.search(r"multiplier|usage|consumption", line, re.I):
            in_meter = True
        elif "$" in line or re.search(r"charges|amount", line, re.I):
            in_meter = False
        if in_meter and re.search(r"\d", line):  # readings, not charges
            k = meter_row(numbers(line))
            if k:
                meter.append((k, bool(FEED.search(line))))
            continue
        if not re.search(r"\d", line):
            label = words if 2 < len(words) < 60 else ""
            continue
        if SKIP.search(line):
            continue
        nums = numbers(line)
        named = words if re.search(r"[a-z]{2}", words, re.I) else label
        if SUPPLY.search(named) and not re.search(r"kwh", line, re.I):
            t = triple(nums, days=True)
            if t and (supply is None or t[0] > supply["days"]):
                supply = {"days": int(t[0]), "rate": t[1], "amount": t[2]}
            continue
        has_kwh = re.search(r"kwh", line, re.I)
        if not (has_kwh or USAGE.search(named) or FEED.search(named)):
            continue
        t = triple(nums)
        if not t:
            continue
        feed = bool(FEED.search(named) or (t[3] and not USAGE.search(named)))
        key = (feed, t[0], t[1], t[2])
        if key in seen:  # the same line repeated on a summary page
            continue
        seen.add(key)
        (feedin if feed else usage).append({"name": named or ("Feed-in" if feed else "Usage"), "kwh": t[0], "rate": t[1], "amount": t[2]})
    # Free power is sometimes left off the charges and only shows up as a meter reading nobody was charged for
    found = []
    free = re.search(r"\bfree (?:usage|power|energy|electricity|time|period|hours?)\b", text, re.I)
    if free and not any(x["rate"] == 0 for x in usage):
        billed = [x["kwh"] for x in usage + feedin]
        spare = []
        for k, feed in meter:
            hit = next((b for b in billed if abs(b - k) <= 0.02), None)
            if hit is not None:
                billed.remove(hit)
            elif not feed:
                spare.append(k)
        if len(spare) == 1:
            usage.append({"name": free[0].title() if free[0].islower() else free[0], "kwh": spare[0], "rate": 0.0, "amount": 0.0})
            found.append(f"Your bill lists {spare[0]:.2f} kWh in the meter readings that it doesn't charge for, so I've added it as free usage.")
    lines = sum(x["amount"] for x in usage) - sum(x["amount"] for x in feedin) + (supply["amount"] if supply else 0)
    gst = money_after((r"\btotal gst\b", r"\bgst\b"), text, gst=True)
    gst = abs(gst) if gst is not None else None
    charges, due = money_after(CHARGES, text), money_after(DUE, text)
    added = False
    if gst and (usage or supply):  # work out from the sums whether the prices already include GST
        for total in (charges, due):
            if total is not None and abs(lines + gst - total) <= 0.06 < abs(lines - total):
                added, charges = True, total
                break
    if charges is None:
        charges = due if due is not None else (round(lines, 2) if usage or supply else None)
    notes = []
    prose = re.sub(r"(?m)^.*(?:\$\s?[\d,.]+(?:\s?cr)?|\S\s{4,}\S.*)$", "\n", text, flags=re.I)  # leave out table rows
    for s in re.split(r"(?<=[.!?])\s+|\n\s*\n", prose):
        s = re.sub(r"\s+", " ", s).strip()
        if 25 <= len(s) <= 260 and CHANGE.search(s) and s not in notes:
            notes.append(s)
    if start and not supply:
        supply = {"days": (end - start).days + 1, "rate": None, "amount": None}
    return {"start": start.isoformat() if start else "", "end": end.isoformat() if end else "", "total": charges,
            "due": due if due is not None and due != charges else None,
            "usage": usage, "feedin": feedin, "supply": supply or {"days": None, "rate": None, "amount": None},
            "gst": gst, "gst_added": added, "notices": notes[:3], "found": found,
            "estimated": bool(re.search(r"\bestimated (?:read|meter|bill|usage)|based on an estimate", text, re.I))}


def clean(b):
    """Check and tidy a bill sent back from the review form."""
    def num(v, what, lo=-100000, hi=100000):
        if v in (None, ""):
            return None
        try:
            v = float(v)
        except (TypeError, ValueError):
            raise BillError(f"{what} needs to be a number.")
        if not lo <= v <= hi:  # also turns away nan and inf
            raise BillError(f"{what} doesn't look right.")
        return v
    if not isinstance(b, dict):
        raise BillError("Nothing to check.")
    try:
        a, z = dt.date.fromisoformat(b.get("start") or ""), dt.date.fromisoformat(b.get("end") or "")
    except (TypeError, ValueError):
        raise BillError("Enter the first and last day of the bill.")
    if z < a:
        raise BillError("The last day is before the first day.")
    if (z - a).days > 370:
        raise BillError("That bill covers more than a year. Check the dates.")
    total = num(b.get("total"), "The charges for this bill")
    if total is None:
        raise BillError("Enter the charges for this bill.")

    def lines(key):
        out = []
        for x in (b.get(key) or [])[:40]:
            k, r, m = (num(x.get("kwh"), "kWh", 0), num(x.get("rate"), "A rate", 0, 1000), num(x.get("amount"), "An amount", 0))
            if k is None and m is None:
                continue
            if k is None:
                raise BillError(f"Enter the kWh for \"{str(x.get('name') or key)[:40]}\", or remove that line.")
            if m is None and r is not None:
                m = round(k * r / 100, 2)
            if r is None and k and m is not None:
                r = round(m / k * 100, 3)
            out.append({"name": str(x.get("name") or ("Feed-in" if key == "feedin" else "Usage")).strip()[:60],
                        "kwh": k, "rate": r or 0, "amount": m or 0})
        return out
    s = b.get("supply") or {}
    days, rate, amount = num(s.get("days"), "Supply days", 0, 400), num(s.get("rate"), "The supply charge", 0, 2000), num(s.get("amount"), "The supply amount", 0)
    if amount is None and days and rate:
        amount = round(days * rate / 100, 2)
    if rate is None and days and amount:
        rate = round(amount / days * 100, 3)
    return {"start": a.isoformat(), "end": z.isoformat(), "total": total, "due": num(b.get("due"), "The amount due"),
            "usage": lines("usage"), "feedin": lines("feedin"), "supply": {"days": days, "rate": rate, "amount": amount},
            "gst": num(b.get("gst"), "GST", 0), "gst_added": bool(b.get("gst_added")),
            "notices": [str(n)[:260] for n in (b.get("notices") or [])[:3]], "estimated": bool(b.get("estimated"))}


def cents(v):
    return f"{v:.3f}".rstrip("0").rstrip(".") + "c"


def compare(bill, settings, computed, cycle=None):
    """Put a bill beside the app's own sums for the same days. Rates are compared with GST included on both sides."""
    tot, plan = computed["totals"], (computed["plans"] or [None])[0]
    set_gst, bill_gst = 1 + (settings.get("gst") or 0) / 100, 1.1 if bill["gst_added"] else 1.0
    notes, rates = [], []
    full = tot["days_with_data"] >= tot["days"]
    if not full:
        notes.append({"level": "info", "text": f"This app has data for {tot['days_with_data']} of the {tot['days']} days on this bill, "
                                               "so its totals are not complete."})

    def side(kind, title, lines, periods, set_mult, bill_mult):
        mine = {}
        for p in periods.values():
            if p["rate"] is not None:
                mine[round(p["rate"] * set_mult, 3)] = mine.get(round(p["rate"] * set_mult, 3), 0) + p["kwh"]
        theirs, names = {}, {}
        for x in lines:
            r = round(x["rate"] * bill_mult, 3)
            r = next((m for m in mine if abs(m - r) <= 0.06), next((m for m in theirs if abs(m - r) <= 0.06), r))
            theirs[r] = theirs.get(r, 0) + x["kwh"]
            names.setdefault(r, x["name"])
        mine_names = {}
        for n, p in periods.items():
            if p["rate"] is not None:
                mine_names.setdefault(round(p["rate"] * set_mult, 3), []).append(n.split(": ")[-1])
        for r in sorted(set(mine) | set(theirs)):
            known = r in mine
            rates.append({"kind": kind, "name": ", ".join(dict.fromkeys(mine_names[r])) if known else names[r], "rate": r,
                          "bill": theirs.get(r), "app": mine.get(r), "known": known})
            if theirs.get(r) and not known:
                near = min(mine, key=lambda m: abs(m - r)) if mine else None
                notes.append({"level": "warn", "about": f"{kind}:{r}", "text": f"The bill has {title} at {cents(r)}/kWh (\"{names[r]}\"), which isn't in your settings."
                              + (f" The closest you have is {cents(near)}." if near is not None else "")})
    if bill["usage"]:
        side("usage", "usage", bill["usage"], plan["usage"]["periods"] if plan else {}, set_gst, bill_gst)
    if bill["feedin"]:
        side("feedin", "feed-in", bill["feedin"], plan["feedin"]["periods"] if plan else {}, 1, 1)
    s = bill["supply"]
    mine = round((settings.get("supply") or 0) * set_gst, 3)
    if s["rate"] and abs(s["rate"] * bill_gst - mine) > 0.11:
        notes.append({"level": "warn", "about": "supply", "text": f"The bill's supply charge is {cents(round(s['rate'] * bill_gst, 3))} a day. Your settings have {cents(mine)}."})
    days = (dt.date.fromisoformat(bill["end"]) - dt.date.fromisoformat(bill["start"])).days + 1
    if cycle:
        n, anchor = cycle
        nxt = dt.date.fromisoformat(bill["end"]) + dt.timedelta(days=1)
        app_start = anchor + dt.timedelta(days=round((nxt - anchor).days / n) * n)
        day = lambda d: f"{d.day} {d.strftime('%b')}"
        if (nxt - anchor).days % n:
            notes.append({"level": "warn", "about": "cycle", "text": f"This bill ran for {days} days, so your next one should start on {day(nxt)}. Your settings use a "
                                                   f"{n}-day cycle, which starts it on {day(app_start)}."})
    use, feed = sum(x["amount"] for x in bill["usage"]) * bill_gst, sum(x["amount"] for x in bill["feedin"])
    sup = (s["amount"] or 0) * bill_gst
    itemised = bool(bill["usage"] or bill["feedin"])
    # a line per retailer discount, fee or carried item isn't read, but whatever the lines don't explain is shown
    other = round(bill["total"] - (use + sup - feed), 2) if itemised else None
    if other is not None and abs(other) < 0.1:
        other = 0
    if other:
        notes.append({"level": "info", "text": f"${abs(other):.2f} of this bill is {'a credit' if other < 0 else 'a charge'} outside the usage, feed-in and supply "
                                               "lines, such as a discount, fee or an earlier balance. This app doesn't work those out."})
    k_in, k_out = sum(x["kwh"] for x in bill["usage"]), sum(x["kwh"] for x in bill["feedin"])
    for what, theirs, ours, on in (("bought", k_in, tot["import"], bill["usage"]), ("sold", k_out, tot["export"], bill["feedin"])):
        if on and full and theirs and abs(ours - theirs) > max(3, theirs * 0.03):
            notes.append({"level": "info", "text": f"The power company's meter shows {theirs:.1f} kWh {what} and this app has {ours:.1f} kWh. "
                                                   "The meter is what you are billed on."})
    if bill["estimated"]:
        notes.append({"level": "info", "text": "The bill mentions an estimated reading, so it may be corrected on a later bill."})
    app_total = plan["total"] if plan else None
    rows = []
    if itemised:
        rows = [{"label": "Usage", "bill": use, "app": plan and plan["usage"]["cost"] * set_gst},
                {"label": "Supply charge", "bill": sup if s["amount"] is not None else None, "app": plan and plan["supply_cost"] * set_gst},
                {"label": "Feed-in credit", "bill": -feed, "app": plan and -plan["feedin"]["cost"]}]
        if other:
            rows.append({"label": "Other items", "bill": other, "app": None})
    return {"days": days, "complete": full, "app_total": app_total, "difference": bill["total"] - app_total if app_total is not None else None,
            "rows": rows, "rates": rates, "notes": notes,
            "kwh": {"bill_in": k_in if bill["usage"] else None, "app_in": tot["import"], "bill_out": k_out if bill["feedin"] else None, "app_out": tot["export"]}}


def next_length(first, nxt, days):
    """How long the bill after this one should run. A bill from the 16th to the 15th is monthly, so its length changes each time."""
    if first.day != nxt.day:
        return days
    y, m = (nxt.year + 1, 1) if nxt.month == 12 else (nxt.year, nxt.month + 1)
    end = dt.date(y + m // 12, m % 12 + 1, 1) - dt.timedelta(days=1)
    return (dt.date(y, m, min(nxt.day, end.day)) - nxt).days


def suggest(bill, settings, slots, today, cycle=None):
    """Settings this bill says should change, for the person to tick. Each one carries the helpers it would set.
    slots: [{"kind", "name", "rate", "eid"}] for the rates switched on in the settings. Old bills suggest nothing."""
    first, last = dt.date.fromisoformat(bill["start"]), dt.date.fromisoformat(bill["end"])
    nxt, out = last + dt.timedelta(days=1), []
    days = (nxt - first).days
    set_gst, bill_gst = 1 + (settings.get("gst") or 0) / 100, 1.1 if bill["gst_added"] else 1.0
    day = lambda d: f"{d.day} {d.strftime('%b %Y')}"
    if cycle:
        n, anchor = cycle
        length = next_length(first, nxt, days)
        if 0 <= (today - nxt).days < length and ((nxt - anchor).days % n or n != length):
            at = anchor + dt.timedelta(days=(today - anchor).days // n * n)
            span = lambda a, k: f"{day(a)} to {day(a + dt.timedelta(days=k - 1))} ({k} days)"
            out.append({"id": "cycle", "about": "cycle", "label": "Current billing cycle", "from": span(at, n), "to": span(nxt, length),
                        "set": [["input_datetime.bill_cycle_start_date", nxt.isoformat()], ["input_number.bill_cycle_days", length]]})
    if not 0 <= (today - last).days <= 60:
        return out
    s = bill["supply"]["rate"]
    if s and abs(s * bill_gst - (settings.get("supply") or 0) * set_gst) > 0.11:
        new = round(s * bill_gst / set_gst, 3)
        out.append({"id": "supply", "about": "supply", "label": "Supply charge", "from": f"{cents(settings.get('supply') or 0)} a day", "to": f"{cents(new)} a day",
                    "set": [["input_number.bill_supply_charge", new]]})
    for kind, lines, sm, bm in (("usage", bill["usage"], set_gst, bill_gst), ("feedin", bill["feedin"], 1, 1)):
        have = {}
        for x in slots:
            if x["kind"] == kind and x["rate"]:
                have.setdefault((x["name"], x["rate"]), []).append(x["eid"])
        theirs = [(x["name"], round(x["rate"] * bm / sm, 3), x["kwh"]) for x in lines if x["rate"]]
        near = lambda a, b: abs(a - b) * sm <= 0.06
        new = [t for t in theirs if not any(near(t[1], r) for _, r in have)]
        old = [k for k in have if not any(near(t[1], k[1]) for t in theirs)]
        words = lambda n: set(re.findall(r"[a-z]+", re.sub(r"feed.?in|usage|step", " ", n.lower())))
        for i, (name, rate, kwh) in enumerate(new):
            fits = [k for k in old if words(k[0]) and words(k[0]) == words(name)]
            if not fits and len(new) == len(old) == 1:
                fits = old
            if len(fits) != 1 or not 0.4 <= rate / fits[0][1] <= 2.5:  # not sure which rate it replaces, so leave it to the person
                continue
            k = fits[0]
            out.append({"id": f"{kind}:{i}", "about": f"{kind}:{round(rate * sm, 3)}", "label": k[0], "from": f"{cents(k[1])}/kWh", "to": f"{cents(rate)}/kWh",
                        "set": [[eid, rate] for eid in have[k]]})
            old.remove(k)
    return out
