import os
import re

import streamlit as st
import pandas as pd
from databricks.sdk import WorkspaceClient
from databricks.sdk.service.sql import StatementParameterListItem

st.set_page_config(page_title="Partner Reconciliation", layout="wide")
st.title("Q3 2026 Partner Reconciliation")
st.caption("Illustrative data")

WAREHOUSE_ID = os.environ.get("WAREHOUSE_ID", "8741b4b5ea4f3f0a")  # Serverless Starter Warehouse
PERIOD = "2026-Q3"
DECIDER = "Region manager"
DONE_MSG = "Logged. Rerun the pipeline to refresh the numbers."


@st.cache_resource
def get_client() -> WorkspaceClient:
    return WorkspaceClient()


@st.cache_data(ttl=120)
def load(table_name: str) -> pd.DataFrame:
    """Load a table from workspace.aa as a pandas DataFrame."""
    w = get_client()
    resp = w.statement_execution.execute_statement(
        warehouse_id=WAREHOUSE_ID,
        statement=f"SELECT * FROM workspace.aa.{table_name}",
        wait_timeout="50s",
    )
    state = getattr(resp.status.state, "value", resp.status.state)  # enum or str depending on SDK version
    if state != "SUCCEEDED":
        error = resp.status.error
        detail = getattr(error, "message", None) or "no detail returned"
        st.error(f"Query failed ({resp.status.state}): {detail}")
        st.stop()
    columns = [c.name for c in resp.manifest.schema.columns]
    rows = [list(r) for r in resp.result.data_array]
    df = pd.DataFrame(rows, columns=columns)
    # statement_execution returns every value as a string; convert numeric columns back
    for col in df.columns:
        converted = pd.to_numeric(df[col], errors="coerce")
        if not ((df[col].notna() & converted.isna()).any()):
            df[col] = converted
    return df


def _params(params: dict | None):
    if not params:
        return None
    return [StatementParameterListItem(name=k, value=None if v is None else str(v))
            for k, v in params.items()]


def run_sql(statement: str, params: dict | None = None) -> bool:
    """Run an INSERT/UPDATE. Shows st.error and returns False on failure.

    Values go in as named parameters (:name) so free text (briefs, details) is never spliced into SQL.
    """
    w = get_client()
    try:
        resp = w.statement_execution.execute_statement(
            warehouse_id=WAREHOUSE_ID,
            statement=statement,
            parameters=_params(params),
            wait_timeout="50s",
        )
    except Exception as exc:  # network / permission errors raised by the SDK
        st.error(f"Write failed: {exc}")
        return False
    state = getattr(resp.status.state, "value", resp.status.state)
    if state != "SUCCEEDED":
        error = resp.status.error
        detail = getattr(error, "message", None) or "no detail returned"
        st.error(f"Write failed ({resp.status.state}): {detail}")
        return False
    return True


@st.cache_data(ttl=120)
def query(statement: str) -> pd.DataFrame:
    """Like load(), for arbitrary SELECTs, and safe on empty results (decision_log, region_briefs start empty)."""
    w = get_client()
    resp = w.statement_execution.execute_statement(
        warehouse_id=WAREHOUSE_ID, statement=statement, wait_timeout="50s",
    )
    state = getattr(resp.status.state, "value", resp.status.state)
    if state != "SUCCEEDED":
        error = resp.status.error
        detail = getattr(error, "message", None) or "no detail returned"
        st.error(f"Query failed ({resp.status.state}): {detail}")
        st.stop()
    columns = [c.name for c in resp.manifest.schema.columns]
    data = (resp.result.data_array if resp.result else None) or []
    df = pd.DataFrame([list(r) for r in data], columns=columns)
    for col in df.columns:
        converted = pd.to_numeric(df[col], errors="coerce")
        if len(df) and not ((df[col].notna() & converted.isna()).any()):
            df[col] = converted
    return df


def money(v) -> str:
    return f"${v:,.0f}" if pd.notna(v) else "n/a"


def short_money(v) -> str:
    v = float(v or 0)
    if abs(v) >= 1_000_000:
        return f"${v / 1_000_000:,.1f}M"
    if abs(v) >= 1_000:
        return f"${v / 1_000:,.0f}K"
    return f"${v:,.0f}"


def pct(v) -> str:
    """actual_vs_plan may be stored as a ratio (0.94) or a percentage (94.0)."""
    if pd.isna(v):
        return "n/a"
    v = float(v)
    return f"{v * 100:.1f}%" if abs(v) <= 5 else f"{v:.1f}%"


def after_decision():
    st.cache_data.clear()
    st.session_state["flash"] = DONE_MSG
    st.rerun()


CURRENCY = st.column_config.NumberColumn(format="$%,.0f")

# ── data ──────────────────────────────────────────────────────────────────────
regions = load("region_summary")
queue = load("approval_queue")
decisions = query("SELECT item_id FROM workspace.aa.decision_log")
decided_ids = set(decisions["item_id"].astype(str)) if len(decisions) else set()

open_items = queue[queue["status"] == "open"]
pending = open_items[~open_items["item_id"].astype(str).isin(decided_ids)]

if msg := st.session_state.pop("flash", None):
    st.success(msg)

tab_rollup, tab_queue, tab_brief = st.tabs(["Country roll-up", "Approval queue", "Region brief"])

# ── Country roll-up ───────────────────────────────────────────────────────────
with tab_rollup:
    on_hold_usd = open_items.loc[open_items["item_type"] == "alias approval", "amount_usd"].sum()

    c1, c2, c3 = st.columns(3)
    c1.metric("Overpayment if claims trusted", money(regions["total_overpayment"].clip(lower=0).sum()))
    c2.metric("Partners on hold", int(regions["partners_on_hold"].sum()),
              f"{short_money(on_hold_usd)} pending approval", delta_color="off")
    c3.metric("Items to approve", len(pending))

    st.subheader("By region")
    table = regions.copy()
    table["status"] = table["partners_on_hold"].apply(
        lambda n: f"{int(n)} partner{'s' if n != 1 else ''} on hold" if n > 0 else "Complete")
    st.dataframe(
        table[["region_name", "manager_name", "total_our_sales", "total_claimed_sales",
               "total_variance", "total_overpayment", "plan_revenue", "actual_vs_plan", "status"]],
        use_container_width=True, hide_index=True,
        column_config={
            "region_name": "Region",
            "manager_name": "Manager",
            "total_our_sales": st.column_config.NumberColumn("Our sales", format="$%,.0f"),
            "total_claimed_sales": st.column_config.NumberColumn("Claimed (approved only)", format="$%,.0f"),
            "total_variance": st.column_config.NumberColumn("Variance", format="$%,.0f"),
            "total_overpayment": st.column_config.NumberColumn("Overpayment", format="$%,.0f"),
            "plan_revenue": st.column_config.NumberColumn("Plan", format="$%,.0f"),
            "actual_vs_plan": st.column_config.NumberColumn("Actual vs. plan", format="%.2f"),
            "status": "Status",
        },
    )

# ── Approval queue ────────────────────────────────────────────────────────────
ALIAS_RE = re.compile(r"""['"“‘]([^'"”’]+)['"”’]""")


def alias_from_details(details: str) -> str | None:
    """The alias is the first quoted string in the details text, e.g. 'Approve alias "Acme Ltd" -> Acme'."""
    m = ALIAS_RE.search(details or "")
    return m.group(1).strip() if m else None


def decide(item: pd.Series, decision: str):
    ok = run_sql(
        "INSERT INTO workspace.aa.decision_log "
        "VALUES (:item_id, :item_type, :decision, :decided_by, current_timestamp(), '')",
        {"item_id": item["item_id"], "item_type": item["item_type"],
         "decision": decision, "decided_by": DECIDER},
    )
    if not ok:
        return
    if decision == "approved" and item["item_type"] == "alias approval":
        alias = alias_from_details(item.get("details"))
        if not alias:
            st.error("Decision logged, but no alias found in the details text, so partner_alias_map was not updated.")
            return
        if not run_sql(
            "UPDATE workspace.aa.partner_alias_map "
            "SET approved_by = :approved_by, approved_date = current_date() "
            "WHERE alias = :alias",
            {"approved_by": DECIDER, "alias": alias},
        ):
            return
    after_decision()


with tab_queue:
    if pending.empty:
        st.info("Nothing waiting for a decision.")
    for _, item in pending.iterrows():
        with st.container(border=True):
            left, right = st.columns([4, 1])
            with left:
                st.markdown(f"**{str(item['item_type']).capitalize()}**  ·  {item.get('partner_name', '')}  ·  "
                            f"{item.get('region_name', '')}")
                st.write(item.get("details", ""))
            with right:
                st.metric("At stake", money(item.get("amount_usd")))
            b1, b2, _ = st.columns([1, 1, 6])
            if b1.button("Approve", key=f"approve_{item['item_id']}", type="primary"):
                decide(item, "approved")
            if b2.button("Reject", key=f"reject_{item['item_id']}"):
                decide(item, "rejected")

# ── Region brief ──────────────────────────────────────────────────────────────
with tab_brief:
    names = dict(zip(regions["region_name"], regions["region_id"]))
    region_name = st.selectbox("Region", list(names))
    region_id = names[region_name]
    r = regions[regions["region_id"] == region_id].iloc[0]

    m1, m2, m3, m4, m5 = st.columns(5)
    m1.metric("Our sales", money(r["total_our_sales"]))
    m2.metric("Actual vs. plan", pct(r["actual_vs_plan"]))
    m3.metric("Variance", money(r["total_variance"]))
    m4.metric("Overpayment", money(max(r["total_overpayment"], 0)))
    m5.metric("Partners on hold", int(r["partners_on_hold"]))

    summary = query(
        "SELECT s.* FROM workspace.aa.partner_quarter_summary s "
        "JOIN workspace.aa.partners p ON s.partner_id = p.partner_id "
        f"WHERE p.region_id = '{region_id}'"  # region_id comes from our own region_summary table
    )
    money_cols = [c for c in summary.columns
                  if pd.api.types.is_numeric_dtype(summary[c])
                  and any(k in c for k in ("sales", "variance", "overpayment", "amount", "revenue"))]
    st.subheader(f"Partners in {region_name}")
    st.dataframe(summary, use_container_width=True, hide_index=True,
                 column_config={c: CURRENCY for c in money_cols})

    # Draft commentary from the numbers only (no LLM yet).
    sentences = [
        f"{region_name} recorded {money(r['total_our_sales'])} in our sales for {PERIOD}, "
        f"{pct(r['actual_vs_plan'])} of plan ({money(r['plan_revenue'])})."
    ]
    if len(summary) and "variance" in summary.columns:
        top = summary.loc[summary["variance"].abs().idxmax()]
        why = top.get("explanation") if "explanation" in summary.columns else None
        sentences.append(
            f"The largest variance is {top.get('partner_name', top.get('partner_id'))} at {money(top['variance'])}"
            + (f": {str(why).rstrip('.')}." if pd.notna(why) and str(why).strip() else ".")
        )
    if "on_hold" in summary.columns:
        held = summary[summary["on_hold"].astype(str).str.lower().isin(["true", "1"])]
        held_names = ", ".join(held.get("partner_name", held.get("partner_id")).astype(str))
    else:
        held_names = ""
    n_hold = int(r["partners_on_hold"])
    if n_hold:
        sentences.append(
            f"{n_hold} partner{'s are' if n_hold != 1 else ' is'} on hold pending approval"
            + (f" ({held_names})" if held_names else "") + ", so their claims are excluded from the totals."
        )
    else:
        sentences.append("No partners are on hold; the region is complete.")
    gap = r["plan_revenue"] - r["total_our_sales"]
    sentences.append(
        f"The region is {money(abs(gap))} {'short of' if gap > 0 else 'ahead of'} plan, "
        f"and overpayment if claims were trusted stands at {money(max(r['total_overpayment'], 0))}."
    )
    draft = " ".join(sentences)

    briefs = query(
        "SELECT region_id, period, final, approved_by, approved_at FROM workspace.aa.region_briefs "
        f"WHERE region_id = '{region_id}' AND period = '{PERIOD}' ORDER BY approved_at DESC LIMIT 1"
    )
    if len(briefs):
        b = briefs.iloc[0]
        st.success(f"Approved by {b['approved_by']} at {b['approved_at']}")
        st.text_area("Approved brief", b["final"], height=180, disabled=True)
    else:
        final = st.text_area("Draft commentary (edit before approving)", draft, height=180,
                             key=f"brief_{region_id}")
        if st.button("Approve brief", type="primary"):
            if run_sql(
                "INSERT INTO workspace.aa.region_briefs "
                "VALUES (:region_id, :period, :draft, :final, :approved_by, current_timestamp())",
                {"region_id": region_id, "period": PERIOD, "draft": draft,
                 "final": final, "approved_by": DECIDER},
            ):
                after_decision()
