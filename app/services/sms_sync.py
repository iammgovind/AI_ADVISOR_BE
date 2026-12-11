import re
from datetime import datetime, timezone

from sqlalchemy.orm import Session

from app.models.expense import Expense
from app.services.statement_parser import suggest_category, _parse_date

# Matches: INR 480.00 debited from A/c XX1234 to Zomato on 15-06-25
# Matches: Rs.220 debited from your HDFC Bank A/c to Uber on 15-06-25
# Matches: INR 1,240.00 debited to Instamart on 15-06-25
_SMS_RE = re.compile(
    r"(?:INR|Rs\.?)\s*([\d,]+\.?\d*)"   # amount
    r".{0,60}?"                            # anything in between
    r"(?:to|at)\s+([A-Za-z0-9 &'_-]{2,40})"  # merchant after "to" or "at"
    r".*?on\s+(\d{1,2}[-/]\d{1,2}[-/]\d{2,4})",  # date after "on"
    re.IGNORECASE,
)


def _parse_bank_sms(sms_text: str) -> list[dict]:
    transactions = []
    for line in sms_text.splitlines():
        line = line.strip()
        if not line:
            continue
        # skip credit SMS
        if re.search(r"\b(credited|credit|received)\b", line, re.IGNORECASE):
            continue
        m = _SMS_RE.search(line)
        if not m:
            continue
        amount_str, merchant, date_str = m.group(1), m.group(2).strip(), m.group(3)
        try:
            amount = abs(float(amount_str.replace(",", "")))
        except ValueError:
            continue
        date = _parse_date(date_str)
        if not date or amount <= 0 or not merchant:
            continue
        transactions.append({"date": date, "description": merchant, "amount": amount})
    return transactions


def sync_sms(db: Session, user_id, sms_text: str) -> dict:
    transactions = _parse_bank_sms(sms_text)

    if not transactions:
        return {"added": 0, "expenses": [], "message": "No debit transactions found in SMS"}

    added = []
    for txn in transactions:
        category, _ = suggest_category(txn["description"])
        expense = Expense(
            user_id=user_id,
            title=txn["description"],
            amount=txn["amount"],
            category=category,
            note="Auto-imported from SMS",
            expense_date=txn["date"].replace(tzinfo=timezone.utc) if txn["date"].tzinfo is None else txn["date"],
        )
        db.add(expense)
        added.append({
            "title": txn["description"],
            "amount": txn["amount"],
            "category": category.value,
            "date": str(txn["date"].date()),
        })

    db.commit()
    return {
        "added": len(added),
        "expenses": added,
        "message": f"✅ Auto-imported {len(added)} expense(s) from SMS",
    }
