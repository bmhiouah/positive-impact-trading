"""Shared visual language for the three paper cockpit views."""

from __future__ import annotations

import html
from typing import Iterable, Optional, Sequence

from plotly.graph_objects import Figure
import streamlit as st

INK = "#132E40"
MUTED = "#465F72"
FAINT = "#526A7D"
BORDER = "#D4E0E7"
SURFACE = "#FFFFFF"
PAGE = "#F1F5F8"
BRAND = "#00697A"
OK = "#116E50"
CASH = "#526B94"
EQUITY = BRAND
UP = OK
DOWN = "#AC3535"
AMBER = "#884909"
GRID = "#DFE8ED"
FONT = 'Inter, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif'

NAV_KEY = "mode"

_SYMBOLS = {"EUR": "€", "USD": "$", "GBP": "£", "CHF": "CHF ", "JPY": "¥"}

_CSS = f"""
<style>
  .stApp {{
    --ink: {INK}; --secondary: {MUTED}; --subtle: {FAINT}; --line: {BORDER};
    --brand: {BRAND}; --positive: {UP}; --negative: {DOWN}; --warn: {AMBER};
    --font: {FONT}; --panel: {SURFACE}; --canvas: {PAGE};
    --shadow: 0 1px 2px #112E400A, 0 4px 14px #112E4005;
    background: var(--canvas); color: var(--ink);
    font-family: var(--font); font-variant-numeric: tabular-nums;
  }}
""" + """
  .stApp .block-container {
    max-width: 1220px; padding: 16px clamp(16px, 3vw, 40px) 64px;
  }
  header[data-testid="stHeader"], [data-testid="stSidebar"],
  [data-testid="stSidebarCollapsedControl"], footer, #MainMenu { display: none; }

  /* The product masthead and primary navigation form a single panel. */
  /* Streamlit offsets markdown wrappers by a paragraph margin. The custom
     blocks need a small gap between headings, numbers and controls. */
  .stApp .stMarkdown div:has(> .pit-proposal) { margin-bottom: 0; }
  .stApp .stMarkdown div:has(> :is(.pit-status, .pit-hero, .pit-section, .pit-metrics,
                                     .pit-callout, .pit-empty)) { margin-bottom: -5px; }
  .st-key-pit_header {
    background: var(--panel); border-radius: 14px; box-shadow: var(--shadow);
  }
  .pit-topline {
    display: flex; align-items: center; flex-wrap: wrap; gap: 6px 20px;
    background: linear-gradient(109deg, #102B3E, #113F4C);
    color: #D6EBEF; border-radius: 14px 14px 0 0; padding: 11px 18px;
    font-size: 13px; line-height: 1.4;
  }
  .pit-topline b {
    display: inline-flex; align-items: center; gap: 11px;
    color: white; font-size: 18px; letter-spacing: -.025em; font-weight: 680;
  }
  .pit-topline b::before {
    content: ""; flex: 0 0 32px; height: 32px; border-radius: 9px;
    background:
      linear-gradient(#B7F3DB 0 0) 7px 16px / 4px 8px no-repeat,
      linear-gradient(#B7F3DB 0 0) 14px 12px / 4px 12px no-repeat,
      linear-gradient(#B7F3DB 0 0) 21px 7px / 4px 17px no-repeat, #0B696A;
  }
  .pit-topline .grow { margin-left: auto; }
  .st-key-pit_header .stButtonGroup {
    border: 1px solid var(--line); border-top: 0; border-radius: 0 0 14px 14px;
    overflow: hidden;
  }
  .st-key-pit_header button[data-variant="segmented_control"] {
    flex: 1 1 0; min-width: 0; padding: 0 6px; margin: 0;
    min-height: 44px; border: 0; border-radius: 0;
    background: var(--panel); color: var(--secondary);
  }
  .st-key-pit_header button[data-variant] p {
    display: flex; align-items: center; justify-content: center; gap: 8px;
    font: 600 14px/1.3 var(--font); color: inherit; margin: 0;
  }
  .st-key-pit_header button[data-variant]:hover { background: #F5F9FA; }
  .st-key-pit_header button[data-variant]:is([data-selected], [aria-checked="true"]) {
    color: var(--brand); background: #E8F6F6;
    box-shadow: inset 0 -3px 0 var(--brand);
  }
  .st-key-pit_header button[data-variant][data-focus-visible] {
    outline: 2px solid var(--brand); outline-offset: -4px;
  }
  /* Streamlit gives the inner label the full button width. Anchor icons to the text. */
  .st-key-pit_header button[data-variant] p::before {
    content: ""; flex: 0 0 18px; height: 18px; background-color: currentColor;
    mask: var(--icon) center / contain no-repeat;
  }
  .st-key-pit_header button[data-variant]:nth-of-type(1) {
    --icon: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' stroke='black' stroke-width='2' stroke-linecap='round' stroke-linejoin='round' fill='none'%3E%3Cpath d='M3 4v16h18M6 14l5-5 4 3 6-7M16 5h5v5'/%3E%3C/svg%3E");
  }
  .st-key-pit_header button[data-variant]:nth-of-type(2) {
    --icon: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' stroke='black' stroke-width='2' stroke-linecap='round' fill='none'%3E%3Cpath d='M3 7h9m6 0h3M3 17h3m6 0h9'/%3E%3Ccircle cx='15' cy='7' r='3'/%3E%3Ccircle cx='9' cy='17' r='3'/%3E%3C/svg%3E");
  }
  .st-key-pit_header button[data-variant]:nth-of-type(3) {
    --icon: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' stroke='black' stroke-width='2' stroke-linecap='round' stroke-linejoin='round' fill='none'%3E%3Cpath d='M6 3h13v18H6a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2ZM4 19a2 2 0 0 1 2-2h13M8 8h7m-7 4h4'/%3E%3C/svg%3E");
  }

  /* Status and headings stay legible without any colour cues. */
  .pit-status { display: flex; flex-wrap: wrap; gap: 6px 8px; }
  .pit-pill, .pit-side {
    display: inline-flex; gap: 7px; align-items: center; border-radius: 6px;
    font: 600 12px/1.4 var(--font); padding: 4px 9px; overflow-wrap: anywhere;
    color: var(--secondary); background: #E1EAF0;
  }
  .pit-pill::before {
    content: ""; flex: 0 0 7px; height: 7px; background: currentColor; border-radius: 50%;
  }
  .pit-pill.info, .pit-side { color: var(--brand); background: #DCF1F2; }
  .pit-pill.ok { color: var(--positive); background: #DCF3E9; }
  .pit-pill.warn { color: var(--warn); background: #FFECCD; }
  .pit-pill.bad { color: var(--negative); background: #FFE8E5; }
  .pit-hero .pit-title {
    font: 680 clamp(26px, 3vw, 32px)/1.15 var(--font); letter-spacing: -.035em;
    color: var(--ink); margin: 0; padding: 0;
  }
  .pit-hero p.pit-sub {
    color: var(--secondary); font: 400 15px/1.45 var(--font); margin: 4px 0 0;
  }
  .pit-section {
    display: flex; align-items: baseline; flex-wrap: wrap; gap: 4px 16px; margin-top: 10px;
  }
  .pit-section h2 {
    font: 670 20px/1.25 var(--font); color: var(--ink); letter-spacing: -.025em;
    margin: 0; padding: 0;
  }
  .pit-section .hint, .pit-foot, .stApp [data-testid="stCaptionContainer"] p {
    color: var(--subtle); font: 400 13px/1.45 var(--font);
  }
  .stApp [data-testid="stCaptionContainer"] { opacity: 1; }
  .pit-section .hint { margin-left: auto; }

  /* Keep account amounts aligned when a label wraps or the screen narrows. */
  .pit-metrics {
    display: grid; grid-template-columns: repeat(var(--columns), minmax(0, 1fr));
    gap: 1px; background: var(--line); border: 1px solid var(--line);
    border-radius: 12px; overflow: hidden; box-shadow: var(--shadow);
  }
  .pit-card {
    container-type: inline-size; background: var(--panel); min-width: 0;
    padding: 17px 20px; overflow-wrap: anywhere;
  }
  .pit-card .label, .pit-callout .cap {
    color: var(--subtle); font: 650 12px/1.4 var(--font); letter-spacing: .045em;
    text-transform: uppercase;
  }
  .pit-card .value {
    font: 670 24px/1.2 var(--font); font-size: clamp(16px, 11cqi, 28px);
    letter-spacing: -.035em; margin-top: 6px; color: var(--ink);
  }
  .pit-card .sub { font-size: 13px; line-height: 1.4; color: var(--secondary); margin-top: 5px; }
  .pit-card:first-child .value, .pit-card.accent-brand .value { color: var(--brand); }
  .pit-card.accent-up .value, .pit-card .sub.up { color: var(--positive); }
  .pit-card.accent-down .value, .pit-card .sub.down { color: var(--negative); }

  /* Human approval surface, separate from study results and notices. */
  .stApp [class*="st-key-pit_proposal_"] {
    background: var(--panel); border-radius: 12px; border-color: var(--line);
    box-shadow: var(--shadow); gap: 10px; padding: 16px;
  }
  .pit-proposal {
    display: flex; flex-wrap: wrap; gap: 6px 10px; align-items: center;
    color: var(--secondary); font-size: 13px;
  }
  .pit-proposal b { color: var(--ink); font-size: 19px; letter-spacing: -.02em; }
  .pit-proposal .detail { margin-left: auto; }
  .pit-levels {
    display: grid; grid-template-columns: repeat(3, 1fr); background: var(--canvas);
    border-radius: 8px; padding: 10px 0; margin-top: 10px;
    font-size: 13px; color: var(--secondary);
  }
  .pit-levels > div { padding: 0 14px; overflow-wrap: anywhere; }
  .pit-levels > div + div { border-left: 1px solid var(--line); }
  .pit-levels strong { display: block; font-size: 17px; color: var(--ink); }
  .pit-levels > div:nth-child(2) strong { color: var(--negative); }
  .pit-levels > div:nth-child(3) strong { color: var(--positive); }
  .pit-callout, .pit-empty {
    background: var(--panel); border: 1px solid var(--line); border-radius: 10px;
    padding: 13px 16px; color: var(--ink); font-size: 14px; line-height: 1.5;
    overflow-wrap: anywhere;
  }
  .pit-callout { border-left: 4px solid var(--brand); }
  .pit-callout .cap { margin-bottom: 5px; color: var(--brand); }
  .pit-callout.warn { background: #FFFAF1; border-left-color: var(--warn); }
  .pit-callout.warn .cap { color: var(--warn); }
  .pit-empty .t { font-size: 16px; font-weight: 650; }
  .pit-empty .d { color: var(--secondary); margin-top: 3px; }

  /* Native widgets keep their keyboard and pointer behaviour. */
  .stApp :is(.stDataFrame, .stPlotlyChart, .stForm, .stExpander details) {
    border-radius: 11px; background: var(--panel); box-shadow: var(--shadow);
  }
  .stApp .stPlotlyChart { outline: 1px solid var(--line); }
  .stApp .stForm, .stApp .stExpander details { border: 1px solid var(--line); }
  .stApp .stExpander summary p { font-weight: 600; font-size: 14px; }
  .stApp .stAlert p { font-size: 14px; line-height: 1.45; }
  .stApp :is(.stButton, .stDownloadButton, .stFormSubmitButton) button {
    min-height: 40px; border-radius: 9px; border: 1px solid #B9CED7;
    background: var(--panel); color: var(--ink);
  }
  .stApp :is(.stButton, .stDownloadButton, .stFormSubmitButton) button p {
    font: 600 14px/1.3 var(--font); color: inherit;
  }
  .stApp :is(.stButton, .stDownloadButton, .stFormSubmitButton) button:enabled:hover {
    border-color: var(--brand); color: var(--brand); background: #F5FCFC;
  }
  .stApp :is(.stButton, .stFormSubmitButton) button[kind="primary"]:enabled {
    background: var(--brand); color: white; border-color: var(--brand);
  }
  .stApp :is(.stButton, .stFormSubmitButton) button[kind="primary"]:enabled:hover {
    background: #005360; color: white;
  }
  .stApp :is(.stButton, .stDownloadButton, .stFormSubmitButton) button:disabled {
    background: #E6ECF1; color: var(--subtle); border-color: var(--line);
    opacity: 1; cursor: not-allowed;
  }
  .stApp button:focus-visible, .stApp summary:focus-visible {
    outline: 2px solid var(--brand); outline-offset: 2px;
  }

  @media (max-width: 900px) {
    .pit-metrics { grid-template-columns: repeat(2, minmax(0, 1fr)); }
    .pit-card:last-child:nth-child(odd) { grid-column: 1/-1; }
    .pit-card { padding: 14px; }
  }
  @media (max-width: 680px) {
    .stApp .block-container { padding: 12px 12px 40px; }
    .pit-topline { padding: 10px 12px; }
    .pit-topline b { font-size: 17px; gap: 8px; }
    .pit-topline .grow, .pit-proposal .detail, .pit-section .hint {
      flex-basis: 100%; font-size: 12px;
    }
    .pit-status { gap: 5px; align-items: center; }
    .pit-pill { padding: 4px 7px; }
    .pit-card { padding: 12px; }
    .pit-card .sub { font-size: 12px; }
    .pit-levels > div { padding: 0 8px; }
    .pit-levels strong { font-size: 15px; }
    .st-key-pit_header button[data-variant] p { font-size: 13px; gap: 5px; }
  }
  @media (max-width: 430px) {
    .st-key-pit_header button[data-variant] p::before { display: none; }
    .pit-card .label { font-size: 11px; letter-spacing: .025em; }
    .stApp [class*="st-key-pit_proposal_"] { padding: 12px; }
  }
  @media (max-width: 350px) {
    .pit-metrics { grid-template-columns: 1fr; }
    .pit-levels { grid-template-columns: 1fr; gap: 4px; }
    .pit-levels > div { display: flex; justify-content: space-between; }
    .pit-levels > div + div { border-left: 0; }
  }
  @media (pointer: coarse) {
    .stApp :is(.stButton, .stDownloadButton, .stFormSubmitButton) button,
    .stApp .stExpander summary { min-height: 44px; }
  }
</style>
"""


def apply() -> None:
    st.html(_CSS)


def esc(value) -> str:
    return html.escape(str(value), quote=True)


def go(page: str) -> None:
    st.session_state[NAV_KEY] = page


def receipt(level: str, message: str) -> None:
    st.session_state["receipt"] = (level, message)
    st.rerun()


def symbol(currency: str = "EUR") -> str:
    return _SYMBOLS.get((currency or "EUR").upper(), f"{currency} ")


def money(value: Optional[float], currency: str = "EUR",
          signed: bool = False) -> str:
    try:
        number = float(value or 0.0)
    except (TypeError, ValueError):
        number = 0.0
    body = f"{symbol(currency)}{abs(number):,.2f}"
    if signed:
        return f"{'+' if number >= 0 else '-'}{body}"
    return f"-{body}" if number < 0 else body


def money_or_dash(value: Optional[float], currency: str = "EUR") -> str:
    if value is None or value == "":
        return "—"
    return money(value, currency)


def pct(value: Optional[float], signed: bool = True) -> str:
    try:
        number = float(value or 0.0)
    except (TypeError, ValueError):
        number = 0.0
    return f"{number:+.2f}%" if signed else f"{number:.2f}%"


def tone_of(value: Optional[float]) -> str:
    try:
        number = float(value or 0.0)
    except (TypeError, ValueError):
        number = 0.0
    if number > 0:
        return "up"
    if number < 0:
        return "down"
    return "mute"


def heading(title: str, subtitle: str) -> None:
    st.markdown(
        "<div class='pit-hero'>"
        f"<h1 class='pit-title'>{esc(title)}</h1>"
        f"<p class='pit-sub'>{esc(subtitle)}</p>"
        "</div>",
        unsafe_allow_html=True,
    )


def page_header(eyebrow: str, title: str, subtitle: str) -> None:
    """Kept so older page modules still import. New pages use ``heading``."""
    heading(title, subtitle)


def card(label: str, value: str, sub: Optional[str] = None,
         tone: str = "default") -> str:
    accent = "" if tone in ("default", "mute") else f" accent-{esc(tone)}"
    sub_class = tone if tone in ("up", "down") else ""
    sub_html = f"<div class='sub {sub_class}'>{esc(sub)}</div>" if sub else ""
    return (
        f"<div class='pit-card{accent}'>"
        f"<div class='label'>{esc(label)}</div>"
        f"<div class='value'>{esc(value)}</div>"
        f"{sub_html}</div>"
    )


def card_row(cards: Sequence[str]) -> None:
    if not cards:
        return
    st.markdown(
        f"<div class='pit-metrics' style='--columns:{len(cards)}'>"
        + "".join(cards) + "</div>",
        unsafe_allow_html=True,
    )


def proposal(symbol: str, quantity: float, currency: str, detail: str,
             kind: str, price: float, stop: float, target: Optional[float]) -> None:
    """Keep the approved reference, stop and target together in quote currency."""
    levels = ((kind, price), ("Stop", stop), ("Target", target))
    cells = "".join(
        f"<div>{esc(label)}<strong>{number:,.2f}</strong></div>"
        if number is not None else f"<div>{esc(label)}<strong>—</strong></div>"
        for label, number in levels
    )
    st.markdown(
        f"<div class='pit-proposal'><b>{esc(symbol)}</b>"
        f"<span class='pit-side'>BUY {quantity:g}</span>{esc(currency)}"
        f"<span class='detail'>{esc(detail)}</span></div>"
        f"<div class='pit-levels'>{cells}</div>",
        unsafe_allow_html=True,
    )


def section(title: str, hint: Optional[str] = None) -> None:
    hint_html = f"<span class='hint'>{esc(hint)}</span>" if hint else ""
    st.markdown(
        "<div class='pit-section'>"
        f"<h2>{esc(title)}</h2>{hint_html}</div>",
        unsafe_allow_html=True,
    )


def pill(text: str, tone: str = "mute") -> str:
    return f"<span class='pit-pill {esc(tone)}'>{esc(text)}</span>"


def pills(items: Iterable[str]) -> None:
    st.markdown(
        "<div class='pit-status'>" + "".join(items) + "</div>",
        unsafe_allow_html=True,
    )


def callout(body: str, tone: str = "info",
            caption: Optional[str] = None) -> None:
    cap = f"<div class='cap'>{esc(caption)}</div>" if caption else ""
    st.markdown(
        f"<div class='pit-callout {esc(tone)}'>{cap}{body}</div>",
        unsafe_allow_html=True,
    )


def empty(title: str, detail: str) -> None:
    st.markdown(
        f"<div class='pit-empty'><div class='t'>{esc(title)}</div>"
        f"<div class='d'>{esc(detail)}</div></div>",
        unsafe_allow_html=True,
    )


def divider() -> None:
    st.markdown("<hr class='pit'/>", unsafe_allow_html=True)


def footer(*lines: str) -> None:
    st.markdown(
        "<div class='pit-foot'>" + "<br/>".join(esc(x) for x in lines) + "</div>",
        unsafe_allow_html=True,
    )


def brand() -> None:
    st.markdown("<b>Positive Impact</b>", unsafe_allow_html=True)


def style_figure(fig: Figure, height: int = 330,
                 y_title: Optional[str] = None,
                 legend: bool = False) -> Figure:
    fig.update_layout(
        height=height,
        margin=dict(l=16, r=18, t=36 if legend else 20, b=14),
        colorway=[BRAND, CASH, UP, AMBER, DOWN],
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        font=dict(family=FONT, size=12, color=MUTED),
        hoverlabel=dict(bgcolor=SURFACE, font_size=12, font_color=INK,
                        bordercolor=BORDER),
        showlegend=legend,
        legend=dict(orientation="h", y=1.03, x=0, yanchor="bottom",
                    font=dict(color=MUTED)) if legend else None,
        xaxis=dict(showgrid=False, linecolor=BORDER, automargin=True,
                   tickfont=dict(color=FAINT), title=None),
        yaxis=dict(showgrid=True, gridcolor=GRID, zeroline=True,
                   zerolinecolor=BORDER, automargin=True,
                   linecolor=BORDER, tickfont=dict(color=FAINT),
                   title=dict(text=y_title, font=dict(color=FAINT))
                   if y_title else None),
    )
    return fig
