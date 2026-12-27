from pathlib import Path
from typing import Any, Tuple

import duckdb
import pandas as pd
import plotly.express as px
import streamlit as st


PROJECT_DIR = Path(__file__).resolve().parent
DATASET_DIR = PROJECT_DIR / "work" / "dataset"
REQUIRED_DATASETS = (
    "orders.csv",
    "stores.csv",
    "experiment_assignment.csv",
    "cost_rider_by_hour.csv",
)
FILTER_CLAUSE = """
WHERE order_date BETWEEN ? AND ?
  AND (? = 'All cities' OR city_clean = ?)
"""


@st.cache_resource
def load_analytics() -> duckdb.DuckDBPyConnection:
    missing_files = [name for name in REQUIRED_DATASETS if not (DATASET_DIR / name).is_file()]
    if missing_files:
        missing_list = ", ".join(missing_files)
        raise FileNotFoundError(
            f"Missing required CSV files in {DATASET_DIR}: {missing_list}"
        )

    connection = duckdb.connect()
    sql_text = (PROJECT_DIR / "solution.sql").read_text(encoding="utf-8")
    schema_sql, marker, _ = sql_text.partition("-- Q1")
    if not marker:
        raise ValueError("solution.sql does not contain its expected '-- Q1' query marker")

    connection.execute(schema_sql)
    connection.execute(
        "CREATE TEMP TABLE dashboard_orders AS SELECT * FROM order_economics"
    )
    connection.execute(
        "CREATE TEMP TABLE dashboard_delivered AS SELECT order_id FROM delivered"
    )
    connection.execute(
        """
        CREATE TEMP TABLE dashboard_data_quality AS
        SELECT
          count(*) FILTER (WHERE NOT test_flag)
            - count(DISTINCT order_id) FILTER (WHERE NOT test_flag)
            AS duplicate_rows_removed,
          count(*) FILTER (WHERE raw_timestamp_utc) AS raw_utc_timestamp_rows
        FROM orders_canonical
        """
    )
    return connection


def query_frame(
    connection: duckdb.DuckDBPyConnection,
    query: str,
    start_date: Any = None,
    end_date: Any = None,
    city: str = "All cities",
) -> pd.DataFrame:
    if start_date is None:
        return connection.execute(query).df()
    return connection.execute(
        query,
        [start_date, end_date, city, city],
    ).df()


def money(value: Any) -> str:
    return "—" if pd.isna(value) else f"₹{value:,.2f}"


def build_chart(data: pd.DataFrame, kind: str, **kwargs: Any) -> Any:
    chart = getattr(px, kind)(data, **kwargs)
    chart.update_layout(
        template="plotly_dark",
        margin=dict(l=12, r=12, t=48, b=12),
        legend_title_text="",
    )
    return chart


st.set_page_config(
    page_title="Zippto Night Owl Analytics",
    page_icon="🌙",
    layout="wide",
)
st.title("🌙 Zippto Night Owl Analytics")
st.caption(
    "Night operations are orders placed from 00:00–03:59 IST. "
    "Launch analysis starts 28 September 2026."
)

connection = load_analytics()
minimum_date, maximum_date = connection.execute(
    "SELECT min(order_date), max(order_date) FROM dashboard_orders"
).fetchone()
cities = [
    row[0]
    for row in connection.execute(
        "SELECT DISTINCT city_clean FROM dashboard_orders ORDER BY city_clean"
    ).fetchall()
]

with st.sidebar:
    st.header("Filters")
    selected_city = st.selectbox("City", ["All cities"] + cities)
    selected_dates = st.date_input(
        "Order date range",
        value=(minimum_date, maximum_date),
        min_value=minimum_date,
        max_value=maximum_date,
    )
    st.divider()
    st.caption("All timestamps are normalized to India Standard Time (IST).")

if isinstance(selected_dates, tuple) and len(selected_dates) == 2:
    start_date, end_date = selected_dates
elif isinstance(selected_dates, tuple) and len(selected_dates) == 1:
    start_date = end_date = selected_dates[0]
else:
    start_date = end_date = selected_dates

parameters: Tuple[Any, Any, str, str] = (
    start_date,
    end_date,
    selected_city,
    selected_city,
)

filtered_where = FILTER_CLAUSE
summary = query_frame(
    connection,
    f"""
    SELECT
      count(*) AS orders,
      sum(net_gmv) AS net_gmv,
      100.0 * count(*) FILTER (WHERE is_night) / nullif(count(*), 0) AS night_share,
      avg(contribution) AS contribution_per_order,
      avg(gmv_num) AS average_gmv,
      100.0 * avg((delivered_num <= promised_num)::INTEGER) AS on_time_pct,
      100.0 * sum(refunded_gmv) / nullif(sum(gmv_num), 0) AS refund_rate
    FROM dashboard_orders
    {filtered_where}
    """,
    *parameters[:2],
    city=selected_city,
)
kpis = summary.iloc[0]

all_delivered = connection.execute(
    "SELECT count(*) FROM dashboard_delivered"
).fetchone()[0]
data_quality = connection.execute(
    "SELECT * FROM dashboard_data_quality"
).df().iloc[0]

metric_columns = st.columns(4)
metric_columns[0].metric("Delivered orders · all weeks", f"{all_delivered:,}")
metric_columns[1].metric("Net GMV · filtered", money(kpis["net_gmv"]))
metric_columns[2].metric(
    "Night-order share · filtered",
    "—" if pd.isna(kpis["night_share"]) else f"{kpis['night_share']:.1f}%",
)
metric_columns[3].metric(
    "Contribution / order · filtered",
    money(kpis["contribution_per_order"]),
)
st.caption(
    f"Showing {int(kpis['orders']):,} delivered orders. "
    f"Duplicate rows removed: {int(data_quality['duplicate_rows_removed']):,} · "
    f"Raw UTC timestamps: {int(data_quality['raw_utc_timestamp_rows']):,}"
)

daypart = query_frame(
    connection,
    f"""
    SELECT
      CASE WHEN is_night THEN 'Night' ELSE 'Day' END AS period,
      count(*) AS orders,
      avg(gmv_num) AS average_gmv,
      100.0 * avg((delivered_num <= promised_num)::INTEGER) AS on_time_pct,
      avg(contribution) AS contribution_per_order,
      100.0 * sum(refunded_gmv) / nullif(sum(gmv_num), 0) AS refund_rate
    FROM dashboard_orders
    {filtered_where}
    GROUP BY 1
    ORDER BY 1
    """,
    start_date,
    end_date,
    city=selected_city,
)
city_metrics = query_frame(
    connection,
    f"""
    SELECT city_clean AS city, count(*) AS orders,
      sum(net_gmv) AS net_gmv,
      avg(contribution) FILTER (WHERE is_night) AS night_contribution
    FROM dashboard_orders
    {filtered_where}
    GROUP BY 1
    ORDER BY net_gmv DESC
    """,
    start_date,
    end_date,
    city=selected_city,
)
hourly = query_frame(
    connection,
    f"""
    SELECT hour_ist, count(*) AS orders,
      avg(gmv_num) AS average_gmv,
      100.0 * avg((delivered_num <= promised_num)::INTEGER) AS on_time_pct,
      avg(contribution) AS contribution_per_order
    FROM dashboard_orders
    {filtered_where}
    GROUP BY 1
    ORDER BY 1
    """,
    start_date,
    end_date,
    city=selected_city,
)
repeat_rate = query_frame(
    connection,
    f"""
    WITH customer_nights AS (
      SELECT customer_id, count(*) AS night_orders
      FROM dashboard_orders
      {filtered_where} AND is_night
      GROUP BY 1
    )
    SELECT
      count(*) FILTER (WHERE night_orders >= 2) AS repeat_customers,
      count(*) AS night_customers,
      100.0 * count(*) FILTER (WHERE night_orders >= 2) / nullif(count(*), 0)
        AS repeat_rate
    FROM customer_nights
    """,
    start_date,
    end_date,
    city=selected_city,
)
experiment = query_frame(
    connection,
    """
    WITH per_user AS (
      SELECT a.customer_id, a.experiment_group, count(o.order_id) AS night_orders
      FROM assignments a
      LEFT JOIN dashboard_orders o
        ON o.customer_id = a.customer_id
        AND o.is_night
        AND o.order_date BETWEEN ? AND ?
        AND (? = 'All cities' OR o.city_clean = ?)
      GROUP BY 1, 2
    ), group_rates AS (
      SELECT experiment_group, count(*) AS assigned_users,
        sum(night_orders) AS night_orders,
        avg(night_orders) AS night_orders_per_user
      FROM per_user
      GROUP BY 1
    ), experiment_lift AS (
      SELECT 100.0 * (
        max(night_orders_per_user) FILTER (WHERE experiment_group = 'free_delivery')
        / nullif(max(night_orders_per_user) FILTER (WHERE experiment_group = 'control'), 0)
        - 1
      ) AS lift_pct
      FROM group_rates
    )
    SELECT g.*, l.lift_pct
    FROM group_rates g CROSS JOIN experiment_lift l
    ORDER BY experiment_group
    """,
    start_date,
    end_date,
    city=selected_city,
)

overview_tab, economics_tab, customer_tab = st.tabs(
    ["Overview", "Unit economics", "Customers & experiment"]
)

with overview_tab:
    left, right = st.columns(2)
    with left:
        st.subheader("Net GMV by city")
        st.plotly_chart(
            build_chart(
                city_metrics,
                "bar",
                x="city",
                y="net_gmv",
                color="city",
                labels={"city": "City", "net_gmv": "Net GMV (INR)"},
            ),
            width="stretch",
        )
    with right:
        st.subheader("Orders and on-time delivery by hour")
        hourly_chart = build_chart(
            hourly,
            "line",
            x="hour_ist",
            y="orders",
            markers=True,
            labels={"hour_ist": "Hour (IST)", "orders": "Orders"},
        )
        hourly_chart.update_xaxes(dtick=1, title="Hour (IST)")
        st.plotly_chart(hourly_chart, width="stretch")
        st.caption(
            "Hourly order volume; on-time delivery is available alongside the day/night breakdown."
        )
    st.subheader("Day vs. night")
    st.dataframe(
        daypart.rename(
            columns={
                "period": "Period",
                "orders": "Orders",
                "average_gmv": "Average GMV (INR)",
                "on_time_pct": "On-time (%)",
                "contribution_per_order": "Contribution / order (INR)",
                "refund_rate": "Refund rate (%)",
            }
        ).style.format(
            {
                "Average GMV (INR)": "₹{:,.2f}",
                "On-time (%)": "{:.2f}%",
                "Contribution / order (INR)": "₹{:,.2f}",
                "Refund rate (%)": "{:.2f}%",
            },
            na_rep="—",
        ),
        width="stretch",
        hide_index=True,
    )

with economics_tab:
    left, right = st.columns(2)
    with left:
        st.subheader("Contribution per order by hour")
        contribution_chart = build_chart(
            hourly,
            "bar",
            x="hour_ist",
            y="contribution_per_order",
            color="contribution_per_order",
            color_continuous_scale="RdYlGn",
            labels={
                "hour_ist": "Hour (IST)",
                "contribution_per_order": "INR / order",
            },
        )
        contribution_chart.update_xaxes(dtick=1)
        st.plotly_chart(contribution_chart, width="stretch")
    with right:
        st.subheader("Night contribution by city")
        night_cities = city_metrics.dropna(subset=["night_contribution"]).sort_values(
            "night_contribution"
        )
        st.plotly_chart(
            build_chart(
                night_cities,
                "bar",
                x="city",
                y="night_contribution",
                color="night_contribution",
                color_continuous_scale="RdYlGn",
                labels={
                    "city": "City",
                    "night_contribution": "INR / night order",
                },
            ),
            width="stretch",
        )
    st.subheader("Refund rate by daypart")
    st.plotly_chart(
        build_chart(
            daypart,
            "bar",
            x="period",
            y="refund_rate",
            color="period",
            labels={"period": "Period", "refund_rate": "Refunded GMV (%)"},
        ),
        width="stretch",
    )

with customer_tab:
    repeat = repeat_rate.iloc[0]
    first, second = st.columns(2)
    first.metric(
        "Night repeat rate",
        "—" if pd.isna(repeat["repeat_rate"]) else f"{repeat['repeat_rate']:.1f}%",
    )
    if not city_metrics.dropna(subset=["night_contribution"]).empty:
        worst_city = city_metrics.dropna(subset=["night_contribution"]).sort_values(
            "night_contribution"
        ).iloc[0]
        second.metric(
            "Lowest night contribution",
            str(worst_city["city"]),
            money(worst_city["night_contribution"]),
        )
    else:
        second.metric("Lowest night contribution", "—")

    st.subheader("Night orders per assigned experiment user")
    st.caption(
        "All assigned customers remain in the denominator, including users with no "
        "night orders in the selected filters."
    )
    st.plotly_chart(
        build_chart(
            experiment,
            "bar",
            x="experiment_group",
            y="night_orders_per_user",
            color="experiment_group",
            labels={
                "experiment_group": "Experiment group",
                "night_orders_per_user": "Night orders / assigned user",
            },
        ),
        width="stretch",
    )
    if not experiment.empty:
        st.metric("Free-delivery lift vs. control", f"{experiment['lift_pct'].iloc[0]:.2f}%")
        st.dataframe(
            experiment.rename(
                columns={
                    "experiment_group": "Group",
                    "assigned_users": "Assigned users",
                    "night_orders": "Night orders",
                    "night_orders_per_user": "Night orders / assigned user",
                    "lift_pct": "Lift vs. control (%)",
                }
            ).style.format(
                {
                    "Night orders / assigned user": "{:.4f}",
                    "Lift vs. control (%)": "{:.2f}%",
                }
            ),
            width="stretch",
            hide_index=True,
        )

st.divider()
st.caption(
    "Source: the supplied order, store, experiment assignment, and hourly rider-cost CSVs. "
    "Definitions and SQL logic are documented in solution.sql."
)
