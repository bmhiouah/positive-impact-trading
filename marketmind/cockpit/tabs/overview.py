"""Charts for the Journal, in account currency."""

import plotly.graph_objects as go

from marketmind.cockpit import theme


def _value_chart(history, original: float, currency: str) -> go.Figure:
    fig = go.Figure()
    fig.add_trace(go.Scatter(
        x=[r["date_utc"] for r in history],
        y=[r["net_liquidation"] for r in history],
        mode="lines+markers", name="Net liquidation",
        line=dict(color=theme.UP, width=2.5),
        marker=dict(size=8, color=theme.UP,
                    line=dict(color=theme.PAGE, width=2)),
        fill="tozeroy", fillcolor="rgba(52,211,153,.10)",
        hovertemplate="%{x}<br>" + theme.symbol(currency)
                      + "%{y:,.2f}<extra></extra>",
    ))
    fig.add_hline(
        y=original, line_dash="dot", line_color=theme.FAINT,
        annotation_text="Original paper money",
        annotation_font=dict(size=11, color=theme.MUTED),
    )
    theme.style_figure(fig, height=290, y_title=currency)
    return fig


def _change_chart(history, currency: str) -> go.Figure:
    fig = go.Figure()
    fig.add_trace(go.Bar(
        name="Trading, FX & other",
        x=[r["date_utc"] for r in history],
        y=[r["trading_pnl"] for r in history],
        marker_color=theme.UP,
        hovertemplate="%{x}<br>Trading, FX & other: " + theme.symbol(currency)
                      + "%{y:,.2f}<extra></extra>",
    ))
    fig.add_trace(go.Bar(
        name="Accrued change",
        x=[r["date_utc"] for r in history],
        y=[r["interest_pnl"] for r in history],
        marker_color=theme.CASH,
        hovertemplate="%{x}<br>Accrued change: " + theme.symbol(currency)
                      + "%{y:,.2f}<extra></extra>",
    ))
    fig.update_layout(barmode="relative")
    theme.style_figure(fig, height=290, y_title=currency, legend=True)
    return fig
