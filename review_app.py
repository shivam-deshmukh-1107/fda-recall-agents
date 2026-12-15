"""Streamlit review UI: each finding with its number, the reviewer's verdict, and what supports it.

Reads one pipeline run's snapshot from PostgreSQL (through reporting.review_data.collect, the same code
as the JSON export). Run: streamlit run review_app.py
"""
import altair as alt
import pandas as pd
import streamlit as st

from core.db import connect
from reporting.review_data import collect

st.set_page_config(page_title="FDA recall findings review", layout="wide")

VERDICT_COLOR = {"CONFIRMED": "green", "ADJUSTED": "orange", "REJECTED": "red"}
# Which category columns each finding's chart compares: (by event = analyst, by product = context, axis title)
PAIRS = {
    1: ("pct_of_events", "product_pct", "Share of all recalls (%)"),
    2: ("class_i_pct", "product_class_i_pct", "Share of the category's recalls that are Class I (%)"),
    3: ("change_pp", "product_change_pp", "Change in share, 2020-21 to 2024-25 (percentage points)"),
}
EVIDENCE_TITLE = {1: "Largest recall events behind it", 2: "Largest Class I recall events behind it",
                  3: "Largest recall events behind it"}


@st.cache_data(ttl=300)
def runs() -> list[tuple[int, str]]:
    """Succeeded runs, newest first, for the sidebar."""
    with connect() as conn:
        return [(r[0], str(r[1])[:16]) for r in conn.execute(
            "SELECT id, finished_at FROM ops.pipeline_runs WHERE status = 'succeeded' ORDER BY id DESC")]


@st.cache_data(ttl=300)
def load(run_id: int) -> dict:
    """All review data for one run (cached for 5 minutes)."""
    return collect(run_id)


def pair_chart(categories: pd.DataFrame, n: int, headline: str) -> alt.Chart:
    """Grouped bars per category: the finding's event count next to the product count."""
    a, b, title = PAIRS[n]
    df = categories[["category", "events", "products", a, b]].dropna(subset=[a, b], how="all")
    long = df.melt(id_vars=["category", "events", "products"], value_vars=[a, b], var_name="count", value_name="value")
    long["count"] = long["count"].map({a: "By recall event (analyst)", b: "By product (context)"})
    long["highlight"] = long["category"] == headline
    order = df.sort_values(a, key=(lambda s: -s.abs()) if n == 3 else (lambda s: -s.fillna(-1)))["category"].tolist()
    return alt.Chart(long).mark_bar().encode(
        y=alt.Y("category:N", sort=order, title=None, axis=alt.Axis(labelLimit=260)),
        yOffset="count:N",
        x=alt.X("value:Q", title=title),
        color=alt.Color("count:N", title=None, legend=alt.Legend(orient="top")),
        opacity=alt.condition("datum.highlight", alt.value(1.0), alt.value(0.5)),
        tooltip=["category", "count", alt.Tooltip("value:Q", format=".1f"), "events", "products"],
    ).properties(height=36 * len(df))


def finding_tab(data: dict, f: dict) -> None:
    """One finding: verdict, numbers, summary, sources, chart, evidence events and SQL."""
    n = f["finding_no"]
    st.subheader(f"Finding {n}: {f['title']}")
    st.markdown(f"**Reviewer verdict:** :{VERDICT_COLOR[f['verdict']]}-badge[{f['verdict']}]")

    c1, c2, c3, c4 = st.columns(4)
    c1.metric(f"Headline ({f['headline_unit']})", f["headline_value"], help=f["category"])
    c2.metric("Robustness recount", "–" if f["alt_value"] is None else f["alt_value"],
              None if f["alt_value"] is None else round(f["alt_value"] - f["headline_value"], 1), delta_color="off",
              help="Each event counted under every category its products carry, instead of its main category")
    c3.metric("Label agreement (blind audit)",
              f"{f['labels_agreed']}/{f['labels_audited']}" if f["labels_audited"] else "–",
              help=f"95% interval {f['ci95_low_pct']}-{f['ci95_high_pct']}% for {f['category']}")
    c4.metric("Counted per product (context)", "–" if f["product_value"] is None else f["product_value"],
              help="Skewed by large multi-product recalls, so not used for the finding")
    st.caption(f"Category: **{f['category']}** · reviewer re-ran the stored query and got {f['reproduced_value']} · "
               f"label agreement 95% interval {f['ci95_low_pct']}-{f['ci95_high_pct']}%")

    left, right = st.columns([3, 2])
    with left:
        st.markdown("##### What the analyst found")
        st.write(f["summary"])
        st.markdown("##### Why the reviewer marked it this way")
        st.write(f["review_reason"])
    with right:
        st.markdown("##### This finding is supported by")
        for s in (a for a in data["attributions"] if a["finding_no"] == n):
            name = f"[{s['name']}]({s['link']})" if s["link"].startswith("https://") else s["name"]
            st.markdown(f"**{s['kind']}** · {name}")
            st.caption(s["detail"])

    st.markdown("##### Per root cause: counted by recall event (the finding) vs by product (context)")
    st.altair_chart(pair_chart(pd.DataFrame(data["categories"]), n, f["category"]), use_container_width=True)

    st.markdown(f"##### {EVIDENCE_TITLE[n]}")
    st.caption("Each event and example recall links to its records in the openFDA API.")
    ev = pd.DataFrame([e for e in data["evidence"] if e["finding_no"] == n])
    st.dataframe(
        ev[["event_url", "firm", "products", "report_year", "classification", "recall_url", "reason"]],
        hide_index=True, use_container_width=True,
        column_config={
            "event_url": st.column_config.LinkColumn("Event", display_text=r"event_id:(\d+)"),
            "recall_url": st.column_config.LinkColumn("Example recall", display_text=r"%22(.+)%22"),
            "firm": "Recalling firm", "products": "Products in event",
            "report_year": st.column_config.NumberColumn("Year", format="%d"), "classification": "Class",
            "reason": st.column_config.TextColumn("Reason (FDA text)", width="large"),
        },
    )
    with st.expander("SQL behind the number"):
        st.code(f["query"], language="sql")


def audit_tab(data: dict) -> None:
    """How good the LLM's categories are: agreement, intervals, kappa and disagreements."""
    meta = data["meta"]
    st.subheader("How good are the LLM's categories?")
    st.write(f"The reviewer drew up to 20 reason texts per category, with probability proportional to how many "
             f"recall events use them, and gave them to a different model (`{meta['review_model']}`) without the "
             f"original label. Agreement is shown with 95% Wilson intervals.")
    c1, c2, c3 = st.columns(3)
    c1.metric("Overall agreement", f"{meta['labels_agreed']}/{meta['labels_audited']}",
              help=f"95% interval {meta['ci95_low_pct']}-{meta['ci95_high_pct']}%")
    c2.metric("95% interval", f"{meta['ci95_low_pct']}-{meta['ci95_high_pct']}%")
    c3.metric("Cohen's kappa", "–" if meta["kappa"] is None else meta["kappa"],
              help="Agreement beyond chance: 1 = perfect, 0 = no better than chance")

    st.markdown("##### Agreement by category")
    st.dataframe(pd.DataFrame(data["categories"])[["category", "labels_agreed", "labels_audited", "label_agreement_pct",
                                                    "ci95_low_pct", "ci95_high_pct", "events"]],
                 hide_index=True, use_container_width=True,
                 column_config={"category": "Root cause", "labels_agreed": "Agreed", "labels_audited": "Audited",
                                "label_agreement_pct": "Agreement %", "ci95_low_pct": "95% CI low %",
                                "ci95_high_pct": "95% CI high %", "events": "Recall events"})

    audits = pd.DataFrame(data["label_audits"])
    st.markdown("##### Where the two models disagree (rows: classifier, columns: auditor)")
    st.dataframe(pd.crosstab(audits["assigned"], audits["judged"]), use_container_width=True)
    st.markdown("##### Every audited label (disagreements first)")
    st.dataframe(audits, hide_index=True, use_container_width=True,
                 column_config={"agrees": "Agree?",
                                "reason_text": st.column_config.TextColumn("Reason (FDA text)", width="large"),
                                "assigned": "Classifier said", "judged": "Auditor said",
                                "events_using": "Events using this text", "judge_note": "Auditor's note"})


def data_tab(data: dict) -> None:
    """Lineage, per-year counts and the run log."""
    meta = data["meta"]
    st.subheader("Where the data came from")
    st.markdown(f"""
1. **Collector** pulls every record with report date 2020-2025 from the
   [openFDA drug enforcement API](https://open.fda.gov/apis/drug/enforcement/) into `raw.drug_enforcement`, as received
   (retrieved {str(meta['fetched_at'])[:10]}).
2. **Cleaner** types and normalizes fields into `clean.recalls` and records any rejected rows.
3. **Classifier** (`{meta['label_model']}`) labels each distinct reason text with one root cause in
   `classified.reason_labels` ({meta['labels_reused']:,} labels reused from earlier runs).
4. **Analyst** counts recall events (`classified.events_labelled`) and writes three findings, each with its SQL,
   to `analysis.findings`.
5. **Reviewer** re-runs each query, recounts it a second way, audits labels with `{meta['review_model']}`,
   and writes verdicts to `review.*`.

Every table is keyed by run, so this page shows run {meta['run_id']}'s own snapshot.
Agents hand off only through PostgreSQL, run in order by a Google ADK SequentialAgent.
Code: [fda-recall-agents @ {meta['commit'][:7]}](https://github.com/shivam-deshmukh-1107/fda-recall-agents/tree/{meta['commit']}).
""")
    yearly = pd.DataFrame(data["yearly"])
    c1, c2 = st.columns(2)
    with c1:
        st.markdown("##### Recall events by report year")
        st.dataframe(yearly, hide_index=True, use_container_width=True,
                     column_config={"year": st.column_config.NumberColumn("Year", format="%d"),
                                    "events": "Recall events", "products": "Products",
                                    "class_i_events": "Class I events", "class_i_pct": "Class I %"})
    with c2:
        st.markdown("##### Run log")
        st.dataframe(pd.DataFrame(data["run_log"]), hide_index=True, use_container_width=True)
    st.altair_chart(
        alt.Chart(yearly.melt(id_vars="year", value_vars=["events", "products"], var_name="count"))
        .mark_line(point=True).encode(x=alt.X("year:O", title="Report year"), y=alt.Y("value:Q", title=None),
                                      color=alt.Color("count:N", title=None), tooltip=["year", "count", "value"]),
        use_container_width=True)


def main() -> None:
    """Page layout: run picker, headline, and one tab per finding plus audit and data tabs."""
    available = runs()
    if not available:
        st.error("No succeeded pipeline run in the database yet. Run `python orchestrator.py` first.")
        return
    run_id = st.sidebar.selectbox("Pipeline run", [r[0] for r in available],
                                  format_func=lambda r: f"Run {r} · {dict(available)[r]} UTC")
    st.sidebar.caption("Each run is a frozen snapshot in PostgreSQL. Refreshes every 5 minutes.")
    data = load(run_id)

    st.title("FDA drug recalls 2020-2025: findings under review")
    verdicts = pd.Series([f["verdict"] for f in data["findings"]]).value_counts()
    tally = ", ".join(f"{n} {v}" for v, n in verdicts.items())
    st.write(f"Why are drugs recalled in the US, which reasons lead to the most serious recalls, and how has that "
             f"changed? Across **{data['meta']['events']:,}** recall events (**{data['meta']['recalls']:,}** recalled "
             f"products), the analyst agent made three findings and the reviewer agent marked **{tally}**.")
    st.caption("Unit of count: the recall event. openFDA lists one record per recalled product, and one event can "
               "cover up to ~200 products, so counting products would let a few large recalls dominate.")

    tabs = st.tabs([f"Finding {f['finding_no']}" for f in data["findings"]] + ["Label audit", "Data & pipeline"])
    for tab, f in zip(tabs, data["findings"], strict=False):  # the last two tabs are audit and data
        with tab:
            finding_tab(data, f)
    with tabs[-2]:
        audit_tab(data)
    with tabs[-1]:
        data_tab(data)


main()
