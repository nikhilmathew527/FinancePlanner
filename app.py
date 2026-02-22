from dataclasses import dataclass, asdict
from typing import Dict, Any, List
from flask import Flask, request, jsonify, render_template

app = Flask(__name__)

DEFAULT_RETURNS = {
    "shares": 0.11,  # SIP equity assumed annual return (11%)
    "bonds":  0.07,  # bonds/debt assumed annual return (7%)
    "gold":   0.06,  # gold assumed annual return (6%)
}

# ----------------------------
# Data model
# ----------------------------

@dataclass
class Goal:
    name: str
    target_amount: float
    target_years: float


# ----------------------------
# Helpers
# ----------------------------

def clamp(x: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, x))


def lifestyle_score(lifestyle: str) -> int:
    """
    Saver   = -10
    Balanced = 0
    Happy   = +10
    """
    lifestyle = (lifestyle or "").lower()
    if lifestyle == "saver":
        return -10
    if lifestyle == "happy":
        return 10
    return 0


def base_investment_split(risk_tolerance: float, lifestyle: str) -> Dict[str, float]:
    """
    Long-term split (shares/bonds/gold) sums to 1.0.
    Lifestyle score tilts shares by +/-5% at +/-10.
    """
    rt = clamp(risk_tolerance, 0, 100) / 100.0
    ls = lifestyle_score(lifestyle)

    # base from risk tolerance
    shares = 0.20 + 0.65 * rt

    # lifestyle tilt: each 10 points -> 5% shift
    shares += (ls * 0.005)

    gold = 0.10
    bonds = 1.0 - (shares + gold)

    shares = clamp(shares, 0.05, 0.90)
    bonds = clamp(bonds, 0.05, 0.90)

    total = shares + bonds + gold
    return {"shares": shares / total, "bonds": bonds / total, "gold": gold / total}


def horizon_split_for_goal(goal_years: float, base_split: Dict[str, float]) -> Dict[str, float]:
    y = max(goal_years, 0.0)

    if y <= 1:
        return {"shares": 0.05, "bonds": 0.90, "gold": 0.05}
    if y <= 3:
        return {"shares": 0.20, "bonds": 0.70, "gold": 0.10}
    if y <= 7:
        return {
            "shares": 0.60 * base_split["shares"] + 0.40 * 0.40,
            "bonds":  0.60 * base_split["bonds"]  + 0.40 * 0.50,
            "gold":   0.60 * base_split["gold"]   + 0.40 * 0.10,
        }
    return dict(base_split)


def compute_emergency_fund_months(lifestyle: str, risk_tolerance: float) -> int:
    rt = clamp(risk_tolerance, 0, 100)
    lifestyle = (lifestyle or "").lower()

    base = 4
    if lifestyle == "saver":
        base = 6
    elif lifestyle == "happy":
        base = 3

    if rt < 35:
        base += 1
    elif rt > 75:
        base -= 1

    return int(clamp(base, 2, 9))


def monthly_goal_sip(goal: Goal, annual_return_guess: float = 0.07) -> float:
    if goal.target_years <= 0.0:
        return goal.target_amount

    n = max(int(round(goal.target_years * 12)), 1)
    r = annual_return_guess / 12.0

    if r <= 0.0:
        return goal.target_amount / n

    denom = ((1 + r) ** n - 1)
    if denom <= 0:
        return goal.target_amount / n

    return goal.target_amount * r / denom


def yearly_projection_table(
    age: int,
    monthly_income_now: float,
    income_growth_pa: float,
    tax_pct: float,
    expense_pct: float,
    years: int,
    invest_split: dict,
    goal_sip_monthly: float,
    returns: dict = None,
    starting_networth: float = 0.0,
    one_time_purchases: List[dict] = None,
    habits_by_year: Dict[int, float] = None,
):
    returns = returns or DEFAULT_RETURNS
    years = max(1, int(years))
    habits_by_year = habits_by_year or {}

    # Map purchases by year: {1: total_amt, 2: total_amt, ...}
    one_time_purchases = one_time_purchases or []
    purchase_by_year: Dict[int, float] = {}
    for p in one_time_purchases:
        yr = int(p.get("year", 1) or 1)
        amt = float(p.get("amount", 0) or 0)
        if yr >= 1 and amt > 0:
            purchase_by_year[yr] = purchase_by_year.get(yr, 0.0) + amt

    # Track net worth by bucket (NOTE: this splits starting net worth into the same invest_split)
    bucket = {
        "shares": float(starting_networth) * float(invest_split.get("shares", 0.0)),
        "bonds":  float(starting_networth) * float(invest_split.get("bonds", 0.0)),
        "gold":   float(starting_networth) * float(invest_split.get("gold", 0.0)),
    }

    rows = []
    annual_income = monthly_income_now * 12.0

    for y in range(1, years + 1):
        # Grow income from year 2 onwards
        if y > 1:
            annual_income *= (1.0 + income_growth_pa)

        annual_tax = annual_income * tax_pct
        annual_post_tax = annual_income - annual_tax
        annual_expenses = annual_post_tax * expense_pct
        annual_surplus = annual_post_tax - annual_expenses

        # Goals first
        annual_goal_contrib = max(0.0, goal_sip_monthly) * 12.0
        annual_after_goals = annual_surplus - annual_goal_contrib
        investable = max(0.0, annual_after_goals)
        habits_cost = float(habits_by_year.get(y, 0.0))
        investable = investable - habits_cost
        # habits can make it negative; treat as 0 investable (it means you consumed that money)
        if investable < 0:
            investable = 0.0

        # Apply purchase (one-time) in this year
        purchase_this_year = purchase_by_year.get(y, 0.0)
        investable_after_purchase = investable - purchase_this_year

        if investable_after_purchase >= 0:
            investable = investable_after_purchase
        else:
            # purchase bigger than investable -> liquidate from existing net worth
            deficit = -investable_after_purchase
            investable = 0.0

            total_assets = bucket["shares"] + bucket["bonds"] + bucket["gold"]
            if total_assets > 0:
                # Liquidate proportionally
                for k in ("shares", "bonds", "gold"):
                    bucket[k] -= deficit * (bucket[k] / total_assets)
                    bucket[k] = max(bucket[k], 0.0)
            # If total_assets == 0, we simply cannot fund it; net worth remains 0

        # Allocate this year's investable to buckets
        invest_shares = investable * float(invest_split.get("shares", 0.0))
        invest_bonds  = investable * float(invest_split.get("bonds", 0.0))
        invest_gold   = investable * float(invest_split.get("gold", 0.0))

        # Grow existing buckets (end-of-year growth)
        bucket["shares"] *= (1.0 + returns["shares"])
        bucket["bonds"]  *= (1.0 + returns["bonds"])
        bucket["gold"]   *= (1.0 + returns["gold"])

        # Add new investments
        bucket["shares"] += invest_shares
        bucket["bonds"]  += invest_bonds
        bucket["gold"]   += invest_gold

        networth = bucket["shares"] + bucket["bonds"] + bucket["gold"]

        rows.append({
            "year": y,
            "age": int(age) + (y - 1),

            "annual_income": round(annual_income, 2),
            "annual_tax": round(annual_tax, 2),
            "annual_post_tax": round(annual_post_tax, 2),
            "annual_expenses": round(annual_expenses, 2),
            "annual_surplus": round(annual_surplus, 2),

            "annual_goal_contrib": round(annual_goal_contrib, 2),
            "one_time_purchase": round(purchase_this_year, 2),

            # This is *after goals and after purchase* (what remains for long-term)
            "annual_investable_after_goals": round(investable, 2),

            "invest_shares": round(invest_shares, 2),
            "invest_bonds": round(invest_bonds, 2),
            "invest_gold": round(invest_gold, 2),

            "ret_shares_pct": round(returns["shares"] * 100.0, 2),
            "ret_bonds_pct": round(returns["bonds"] * 100.0, 2),
            "ret_gold_pct": round(returns["gold"] * 100.0, 2),

            "bal_shares": round(bucket["shares"], 2),
            "bal_bonds": round(bucket["bonds"], 2),
            "bal_gold": round(bucket["gold"], 2),
            "networth": round(networth, 2),
            "habits_cost": round(habits_cost, 2),
        })

    return rows


# ----------------------------
# Core engine
# ----------------------------

def plan_budget_and_investments(payload: Dict[str, Any]) -> Dict[str, Any]:
    # Basic inputs
    age = int(payload.get("age", 0) or 0)
    lifestyle = payload.get("lifestyle", "balanced")
    risk_tolerance = float(payload.get("risk_tolerance", 50))

    income = float(payload.get("income", 0))
    income_growth_pa = float(payload.get("income_growth_pa", 0)) / 100.0
    tax_pct = float(payload.get("tax_pct", 0)) / 100.0
    expense_pct = float(payload.get("expense_pct", 0)) / 100.0
    daily_habits = payload.get("daily_habits", []) or []

    # Parse goals
    raw_goals = payload.get("goals", []) or []
    goals: List[Goal] = []
    for g in raw_goals:
        name = (g.get("name") or "").strip()
        if not name:
            continue
        goals.append(
            Goal(
                name=name,
                target_amount=float(g.get("target_amount", 0)),
                target_years=float(g.get("target_years", 0)),
            )
        )


    raw_p = payload.get("one_time_purchases", []) or []
    purchases = []
    for p in raw_p:
        nm = (p.get("name") or "").strip()
        amt = float(p.get("amount", 0) or 0)
        yr = int(p.get("year", 1) or 1)
        if nm and amt > 0 and yr >= 1:
            purchases.append({"name": nm, "amount": amt, "year": yr})


    # Projection years (after goals parsed)
    projection_years = payload.get("projection_years")
    if projection_years is None:
        max_goal_years = max([g.target_years for g in goals], default=10)
        projection_years = int(clamp(max_goal_years, 1, 40))
    else:
        projection_years = int(clamp(float(projection_years), 1, 60))


    habits_map = habits_cost_by_year(daily_habits, projection_years)

    # Lifestyle affects expense %: each point = 0.5% shift, so +/-10 => +/-5%
    ls = lifestyle_score(lifestyle)
    expense_pct = clamp(expense_pct + (ls * 0.005), 0.05, 0.95)

    # Monthly budget
    monthly_income = income
    monthly_tax = monthly_income * tax_pct
    monthly_post_tax = monthly_income - monthly_tax
    monthly_expenses = monthly_post_tax * expense_pct
    monthly_surplus = monthly_post_tax - monthly_expenses

    # Emergency fund
    ef_months = compute_emergency_fund_months(lifestyle, risk_tolerance)
    ef_target_amount = monthly_expenses * ef_months

    # Investment split
    base_split = base_investment_split(risk_tolerance, lifestyle)

    # Goal SIPs
    goal_plans = []
    total_goal_sip = 0.0

    for goal in goals:
        if goal.target_years <= 3:
            ret = 0.05
        elif goal.target_years <= 7:
            ret = 0.07
        else:
            ret = 0.10

        sip = max(0.0, monthly_goal_sip(goal, annual_return_guess=ret))
        split = horizon_split_for_goal(goal.target_years, base_split)

        goal_plans.append({
            "goal": asdict(goal),
            "assumed_annual_return": ret,
            "required_monthly_sip": sip,
            "investment_split": split
        })
        total_goal_sip += sip

    remaining_after_goals = monthly_surplus - total_goal_sip

    actions = []
    if monthly_surplus <= 0:
        actions.append("Your expenses+taxes exceed income. Reduce expense %, increase income, or adjust taxes if applicable.")
    if remaining_after_goals < 0:
        actions.append("Goal SIPs exceed monthly surplus. Extend goal timelines, reduce goal amounts, or reduce expenses.")

    invest_long_term = max(0.0, remaining_after_goals)
    long_term_alloc = {
        "shares": invest_long_term * base_split["shares"],
        "bonds":  invest_long_term * base_split["bonds"],
        "gold":   invest_long_term * base_split["gold"],
    }

    next_year_income_monthly = monthly_income * (1 + income_growth_pa)

    starting_networth = float(payload.get("starting_networth", 0) or 0)

    yearly_with = yearly_projection_table(
        age=age,
        monthly_income_now=monthly_income,
        income_growth_pa=income_growth_pa,
        tax_pct=tax_pct,
        expense_pct=expense_pct,
        years=projection_years,
        invest_split=base_split,
        goal_sip_monthly=total_goal_sip,
        returns=DEFAULT_RETURNS,
        starting_networth=starting_networth,
        one_time_purchases=purchases,
        habits_by_year=habits_map
    )

    yearly_skip = yearly_projection_table(
        age=age,
        monthly_income_now=monthly_income,
        income_growth_pa=income_growth_pa,
        tax_pct=tax_pct,
        expense_pct=expense_pct,
        years=projection_years,
        invest_split=base_split,
        goal_sip_monthly=total_goal_sip,
        returns=DEFAULT_RETURNS,
        starting_networth=starting_networth,
        one_time_purchases=purchases,
        habits_by_year={}  # skipping habits means no habit cost
    )


    merged = []
    for a, b in zip(yearly_with, yearly_skip):
        a["networth_if_skip"] = b["networth"]
        a["networth_delta"] = round(b["networth"] - a["networth"], 2)
        merged.append(a)

    yearly = merged

    return {
        "inputs_normalized": {
            "income_monthly": monthly_income,
            "income_growth_pa": income_growth_pa,
            "expense_pct_effective": expense_pct,
            "tax_pct": tax_pct,
            "risk_tolerance": risk_tolerance,
            "lifestyle": lifestyle,
        },
        "monthly_breakdown": {
            "tax": monthly_tax,
            "post_tax_income": monthly_post_tax,
            "expenses": monthly_expenses,
            "surplus_before_goals": monthly_surplus,
            "total_goal_sip": total_goal_sip,
            "surplus_after_goals": remaining_after_goals,
        },
        "emergency_fund": {
            "target_months": ef_months,
            "target_amount": ef_target_amount,
            "note": "Build this in cash/liquid funds before taking aggressive risk (rule-of-thumb)."
        },
        "goals": goal_plans,
        "long_term": {
            "base_split": base_split,
            "monthly_amount": invest_long_term,
            "monthly_allocation": long_term_alloc
        },
        "projection": {
            "next_year_monthly_income_estimate": next_year_income_monthly
        },
        "flags": {
            "has_shortfall": remaining_after_goals < 0,
            "actions": actions
        },
        "profile": {"age": age, "starting_networth": starting_networth},
        "assumptions": {"returns": DEFAULT_RETURNS},
        "yearly_projection": {"years": projection_years, "rows": yearly},
        "one_time_purchases": purchases,
        "daily_habits": daily_habits,

    }


def habits_cost_by_year(daily_habits: List[dict], max_years: int) -> Dict[int, float]:
    """
    Returns {year: total_habit_cost_that_year}
    cost_per_day * (days_per_week/7) * 365, active between start_year and end_year inclusive.
    """
    by_year: Dict[int, float] = {}
    for h in (daily_habits or []):
        name = (h.get("name") or "").strip()
        if not name:
            continue
        cost_per_day = float(h.get("cost_per_day", 0) or 0)
        days_per_week = float(h.get("days_per_week", 7) or 7)
        start_year = int(h.get("start_year", 1) or 1)
        end_year = int(h.get("end_year", max_years) or max_years)

        if cost_per_day <= 0:
            continue
        days_per_week = clamp(days_per_week, 1, 7)

        annual_cost = cost_per_day * (days_per_week / 7.0) * 365.0

        start_year = max(1, start_year)
        end_year = min(max_years, max(start_year, end_year))

        for y in range(start_year, end_year + 1):
            by_year[y] = by_year.get(y, 0.0) + annual_cost

    return by_year

def human_readable_plan(result: Dict[str, Any]) -> str:
    mb = result["monthly_breakdown"]
    ef = result["emergency_fund"]
    lt = result["long_term"]
    goals = result["goals"]

    lines = []
    lines.append("📊 MONTHLY SUMMARY")
    lines.append(f"- You earn ₹{mb['post_tax_income']:.0f} after tax.")
    lines.append(f"- You spend ₹{mb['expenses']:.0f} per month.")
    lines.append(f"- You save ₹{mb['surplus_before_goals']:.0f} before goals.")
    lines.append("")
    lines.append("🛟 EMERGENCY FUND")
    lines.append(f"- Target: ₹{ef['target_amount']:.0f} ({ef['target_months']} months of expenses).")

    if goals:
        lines.append("")
        lines.append("🎯 GOALS")
        for g in goals:
            goal = g["goal"]
            split = g["investment_split"]
            lines.append(f"- {goal['name']}: ₹{goal['target_amount']:.0f} in {goal['target_years']} years")
            lines.append(f"  → SIP needed: ₹{g['required_monthly_sip']:.0f}/month")
            lines.append(f"  → Mix: {split['shares']*100:.0f}% Shares, {split['bonds']*100:.0f}% Bonds, {split['gold']*100:.0f}% Gold")

    lines.append("")
    lines.append("📈 LONG-TERM INVESTING")
    split = lt["base_split"]
    lines.append(f"- After goals: ₹{lt['monthly_amount']:.0f}/month for wealth building")
    lines.append(f"- Allocation: {split['shares']*100:.0f}% Shares, {split['bonds']*100:.0f}% Bonds, {split['gold']*100:.0f}% Gold")

    if result["flags"]["has_shortfall"]:
        lines.append("")
        lines.append("⚠ WARNING")
        for a in result["flags"]["actions"]:
            lines.append(f"- {a}")

    rows = result.get("yearly_projection", {}).get("rows", [])
    if rows:
        last = rows[-1]
        delta = float(last.get("networth_delta", 0) or 0)
        if delta > 0:
            lines.append("")
            lines.append("🚭 HABITS IMPACT")
            lines.append(f"- If you stop the listed daily habits, your projected net worth could be higher by about ₹{delta:.0f} by year {last.get('year')}.")

    return "\n".join(lines)


# ----------------------------
# Web routes
# ----------------------------

@app.route("/", methods=["GET"])
def index():
    return render_template("index.html")


@app.route("/api/plan", methods=["POST"])
def api_plan():
    payload = request.get_json(force=True, silent=False)
    result = plan_budget_and_investments(payload)
    readable = human_readable_plan(result)
    return jsonify({"summary": readable, "raw_data": result})


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=True)



