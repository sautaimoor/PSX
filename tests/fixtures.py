"""Synthetic page modelled on the description of the Investing.com OGDC technical page.
It is NOT a copy of the real page; run `psx_cli.py selftest` to test the real one."""
TECH_HTML = """<html><head><title>OGDC Technical Analysis, RSI and Moving Averages - Investing.com</title></head><body>
<h1>Oil and Gas Development Co Ltd (OGDC)</h1>
<table><tr><td></td><td>Symbol</td><td></td><td>Exchange</td><td></td><td>Currency</td></tr>
<tr><td></td><td>OGDC</td><td>&middot;</td><td>Karachi</td><td>&middot;</td><td>PKR</td><td>Delayed</td></tr></table>
<div><span>OGDC technical summary</span>
<button><span>1 Min</span><span>Unlock</span></button><button><span>30 Min</span><span>Neutral</span></button>
<button><span>Hourly</span><span>Strong Sell</span></button><button><span>Daily</span><span>Strong Sell</span></button>
<button><span>Weekly</span><span>Neutral</span></button><button><span>Monthly</span><span>Strong Buy</span></button></div>
<table><tr><td>Moving Averages:</td><td>Sell</td><td>Buy: (5)</td><td>Sell: (7)</td></tr>
<tr><td>Technical Indicators:</td><td>Strong Sell</td><td>Buy: (0)</td><td>Sell: (9)</td></tr></table>
<table><tr><th>Name</th><th>Value</th><th>Action</th></tr>
<tr><td>RSI(14)</td><td>44.328</td><td>Sell</td></tr>
<tr><td>STOCH(9,6)</td><td>27.590</td><td>Sell</td></tr>
<tr><td>STOCHRSI(14)</td><td>25.209</td><td>Sell</td></tr>
<tr><td>MACD(12,26)</td><td>-0.598</td><td>Sell</td></tr>
<tr><td>ADX(14)</td><td>8.909</td><td>Neutral</td></tr>
<tr><td>Williams %R</td><td>-57.971</td><td>Sell</td></tr>
<tr><td>CCI(14)</td><td>-42.4103</td><td>Neutral</td></tr>
<tr><td>ATR(14)</td><td>0.9862</td><td>Less Volatility</td></tr>
<tr><td>Highs/Lows(14)</td><td>-0.2750</td><td>Sell</td></tr>
<tr><td>Ultimate Oscillator</td><td>44.526</td><td>Sell</td></tr>
<tr><td>ROC</td><td>-0.305</td><td>Sell</td></tr>
<tr><td>Bull/Bear Power(13)</td><td>-0.5863</td><td>Sell</td></tr></table>
<table><tr><th>Name</th><th>Simple</th><th>Exponential</th></tr>
<tr><td>MA5</td><td>310.02 Buy</td><td>310.14 Buy</td></tr>
<tr><td>MA10</td><td>310.37 Buy</td><td>310.39 Buy</td></tr>
<tr><td>MA20</td><td>311.06 Sell</td><td>310.86 Sell</td></tr>
<tr><td>MA50</td><td>311.97 Sell</td><td>311.82 Sell</td></tr>
<tr><td>MA100</td><td>313.88 Sell</td><td>312.04 Sell</td></tr>
<tr><td>MA200</td><td>309.69 Buy</td><td>311.36 Sell</td></tr></table>
<table><tr><th>Name</th><th>S3</th><th>S2</th><th>S1</th><th>Pivot Points</th><th>R1</th><th>R2</th><th>R3</th></tr>
<tr><td>Classic</td><td>308.36</td><td>308.70</td><td>309.18</td><td>309.52</td><td>310.00</td><td>310.34</td><td>310.82</td></tr></table>
</body></html>"""

NEWS_HTML = """<html><body><div class="news"><article><a href="/news/stock-market-news/ogdc-announces-quarterly-results-and-dividend-3123456">OGDC announces quarterly results and interim dividend</a><time datetime="2026-04-29">Apr 29</time></article>
<article><a href="/news/economy/pakistan-policy-rate-held-3123400">State Bank of Pakistan holds policy rate steady this quarter</a></article>
<a href="/news/x">Short</a></div></body></html>"""

COMPONENTS_HTML = """<html><body><nav><a href="/equities/trending-stocks">Trending Stocks</a><a href="/equities/united-states">United States</a></nav>
<table>
<tr><td></td><td><a href="/equities/oil---gas-dev">Oil and Gas Development Co Ltd</a></td><td>303.17</td><td>304.00</td><td>-2.20%</td></tr>
<tr><td></td><td><a href="/equities/pakistan-petroleum">Pakistan Petroleum</a></td><td>231.50</td><td>232.00</td><td>-1.0%</td></tr>
<tr><td></td><td><a href="/equities/hub-power-co">Hub Power</a></td><td>206.00</td><td>207.00</td><td>3.0%</td></tr>
<tr><td></td><td><a href="/equities/banu-woolen">Bannu Woollen Mills</a></td><td>1,221.9</td><td>1,222.0</td><td>0.4%</td></tr>
<tr><td></td><td><a href="/equities/engro-corp">Engro Corporation</a></td><td>345.00</td><td>346.00</td><td>0.1%</td></tr></table></body></html>"""

INDEX_HTML = """<html><body><table><thead><tr><th>SYMBOL</th><th>LDCP</th><th>CURRENT</th><th>CHANGE</th><th>CHANGE (%)</th><th>VOLUME</th></tr></thead><tbody>
<tr><td><a href="/company/OGDC" title="Oil &amp; Gas Development Company Limited"><strong>OGDC</strong></a></td><td>310.00</td><td>303.17</td><td>-6.83</td><td>-2.20%</td><td>1,234,567</td></tr>
<tr><td><a href="/company/HUBC"><strong>HUBC</strong></a></td><td>200.00</td><td>206.00</td><td>6.00</td><td>3.00%</td><td>900,000</td></tr>
<tr><td>--</td><td>1</td><td>--</td><td>0</td><td>0</td><td>0</td></tr></tbody></table></body></html>"""

# Format taken from the real PSX closing market summary (sample rows, 27 Nov 2026).
SUMMARY = """27NOV2026|786|0813|786 Invest Ltd|21.61|22.1|21|21.24|63308|21.98|||
27NOV2026|ABL|0807|Allied Bank Ltd|170.9|170.9|168.01|170.69|22268|171.19|||
27NOV2026|KSE30-DEC|41|KSE30|0.0|0|0|52341|0|52522|||
27NOV2026|DEAD|0801|No Trades|0|0|0|0|0|10|||
garbage line
"""
