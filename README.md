# Crypto Momentum Scanner

Watches free, public crypto market data and shows you which tokens are
**speeding up**: volume jumping above its normal pace, buyers outnumbering
sellers, and price rising steadily rather than in one spike.

> **It never trades.** It only watches and reports. You decide what to do,
> and you place any trade yourself.

## What works so far (all 6 phases)

| Phase | What it adds | Status |
|---|---|---|
| 1 | Settings, database, DexScreener + GeckoTerminal data, console list of top movers | **Done** |
| 2 | Safety checks (Solana mint/freeze authority, EVM honeypot/tax checks) | **Done** |
| 3 | Combined score + Telegram phone alerts with suggested trades | **Done** |
| 4 | Paper-trade tracking + `report.bat` performance report | **Done** |
| 5 | Reddit mention tracking | **Skipped**: Reddit now requires manual approval for all API access (see below) |
| 6 | Telegram channel mention tracking | **Done** (optional; needs a one-time login) |

Right now, every scan does this:

1. Pulls the tokens that are **trending, boosted, or newly listed** on each chain
   you've turned on (Solana, Ethereum, Base, BNB Chain and Arbitrum by default).
2. Looks up each token's most liquid trading pool and saves a snapshot:
   price, 5m/1h/6h price change, volume, buy/sell counts, liquidity, market
   cap and pool age.
3. Keeps re-checking those tokens for 2 hours, so it learns each one's
   "normal" volume and can spot sudden jumps.
4. Removes anything below the basic filters (default: under $25k liquidity,
   under $50k volume in the last hour, or less than 10 minutes old).
5. Runs **safety checks** on the highest-momentum tokens that passed the
   filters (details below), and hides any that fail.
6. Works out a **combined score** (momentum + safety margin, plus social
   buzz from phase 5 on) and prints the top tokens in a table.
7. Sends a **phone alert** when a token's combined score reaches 70, with a
   suggested trade. Tokens that failed safety are never alerted.
8. **Paper-trades every alert.** It follows the price for 4 hours and records
   whether the suggested take-profit or stop-loss would have hit first, and
   the result after costs. `report.bat` sums it all up.
9. **Tests its own strategy.** The strategy lab replays saved data to find
   which entry/exit setup really makes money and switches to it (below).
10. **Learns from every trade.** Each closed trade gets a review (what went
   well, what went wrong, the lesson), and every 6 hours the bot re-analyses
   all past trades to tune its exits and avoid entry patterns that keep
   losing. See "Self-learning" below.

---

## Setup (one time, about 5 minutes)

1. **Install Python 3.11 or newer** from <https://www.python.org/downloads/>.
   On the first installer screen, **tick "Add python.exe to PATH"**.
2. **Put this folder somewhere permanent**, for example `C:\CryptoScanner`.
3. **Double-click `setup.bat`.** (Run it again after any update that adds
   new features, so newly required packages get installed.) It creates a private Python environment in a
   `.venv` folder, installs what the scanner needs, creates your `.env`
   secrets file, and checks `config.yaml`. Wait for "Setup complete".

That's all the scanner itself needs. Phone alerts need a free Telegram bot;
see **Phone alerts** below.

## Phone alerts (Telegram)

One-time setup, about 2 minutes:

1. In Telegram, open **@BotFather** (blue checkmark) and send `/newbot`. Pick a
   name, then a username ending in `bot`.
2. BotFather replies with a **token** like `123456789:AAH...`. Keep it private.
3. Open your new bot's chat, press **Start**, and send it any message.
4. In your browser, open
   `https://api.telegram.org/botYOUR_TOKEN/getUpdates`, with your token in
   place of `YOUR_TOKEN`. Note that it's **bot** followed straight by the token.
   Find `"chat":{"id":` followed by a number. That number is your **chat ID**.
5. Open `.env` in Notepad (right-click, **Open with**, **Notepad**) and fill in:
   ```
   TELEGRAM_BOT_TOKEN=123456789:AAH...
   TELEGRAM_CHAT_ID=987654321
   ```
6. Double-click **`test-alert.bat`**. You should get a test message on your
   phone. If not, it tells you in plain English what to fix.

Optional Discord: in a channel's settings, go to **Integrations**, then
**Webhooks**, then **New Webhook**. Copy the URL into `.env` as
`DISCORD_WEBHOOK_URL=...` and set `alerts.discord: true` in `config.yaml`.

**What an alert contains:** token, chain, contract address, price, 5m/1h
change, volume, liquidity, market cap, age, buy/sell ratio, social trend,
every safety result, the score breakdown, a risk level (LOW, MEDIUM or HIGH,
with reasons), and a DexScreener link.

**Suggested trade** (a suggestion only; the tool never trades): entry at the
current price, take-profit +15%, stop-loss −8%, and a $50 size. It also
estimates round-trip costs: fees of about 1%, plus slippage estimated from
the pool's liquidity. If those costs would eat more than half the
take-profit gain, the alert warns you.

**When alerts fire:**
- The combined score must reach `alerts.score_threshold` (default 70).
- The token must pass safety. UNVERIFIED tokens can alert, clearly marked,
  unless you set `send_unverified: false`.
- Each token then has a 60-minute cooldown, unless its score jumps 15 or
  more points again.
- At most 3 alerts are sent per scan.

All of these are in the `scoring:`, `alerts:` and `trade:` sections of
`config.yaml`.

## Running it

- **Double-click `run.bat`.** It scans about every 90 seconds and keeps going
  until you close the window or press `Ctrl+C`.
- To do one scan and stop, open a Command Prompt in this folder and type
  `run.bat --once`.
- `run.bat --dry-run` prints alerts in the window instead of sending them to
  your phone. It's handy for trying out new settings. Alerts are still saved
  for the paper-trade report.

If the internet or a data source goes down, the scanner logs the problem and
tries again on the next scan. It won't crash.

### Reading the table

```
 Score   Token    Chain            Price       5m       1h   Vol 5m   Vol 1h   Vol x   Buys     Liq    MCap   Age   Sig
    85   ROCKET   Solana       $0.004210    +6.2%   +18.5%     $42k    $160k    3.9x    72%   $210k   $3.8M    5h   VBU
```
(This row is made-up sample data, shown only to explain the columns.)

| Column | Meaning |
|---|---|
| Score | Combined score, 0–100. Alerts fire when it reaches your threshold. |
| Mom | Momentum alone, 0–100. Higher means accelerating harder. Hidden first in narrow windows. |
| 5m / 1h | Price change over the last 5 minutes / 1 hour |
| Vol 5m / Vol 1h | Dollar volume traded in the last 5 minutes / 1 hour |
| Vol x | Last 5 minutes of volume compared with its normal pace. `3.9x` means almost 4× faster than usual. |
| Buys | Share of trades in the last 5 minutes that were buys |
| Liq | Money in the trading pool. Low liquidity means big price swings when you trade. |
| MCap | Market cap (or fully-diluted value if market cap isn't known) |
| Age | How long the trading pool has existed |
| Sig | **V** = volume at least 2× normal, **B** = at least 60% buys, **U** = price up over both 5m and 1h, **!** = the whole move came in one giant candle (score cut in half) |
| Safety | **OK** = passed every check, **UNVER** = one or more checks couldn't be done, **FAIL** = failed a check (hidden by default), **-** = not checked yet |

Below the table, **Safety notes** explain in plain words why any listed token
is UNVERIFIED. Then there's a chart link for the #1 token.

If your window is too narrow for every column, the least important ones are
hidden and listed underneath. Make the window wider to see them.

## Safety checks

Safety checks are **hard gates**: a token that fails any of them is never
alerted. If a check can't be finished (a site is down, or has no data on the
token), the token is marked **UNVERIFIED** instead of being quietly passed.
No automated check can catch every scam, so treat OK as "no red flags found",
not "safe".

**Solana tokens** (data from RugCheck; Solana's public server as a backup):
- **Mint authority revoked.** Otherwise the creator can print unlimited new tokens.
- **Freeze authority revoked.** Otherwise the creator can freeze your wallet so you can't sell.
- **LP burned or locked (at least 80%).** Otherwise the creator can pull the
  liquidity. Tokens still on a pump.fun-style bonding curve have no LP to
  pull, so they pass this check.
- **No other RugCheck "danger" warnings**, such as dangerous Token-2022
  features or the token being flagged as already rugged.

**EVM tokens** (Ethereum, Base, BNB Chain, Arbitrum; data from GoPlus, with
honeypot.is as a second opinion):
- **Not a honeypot**, meaning you can actually sell. If either source says
  it's a honeypot, it fails.
- **Buy and sell tax at or below 10%.** When both sources report a tax, the
  higher one is used.
- **Contract source code published**, so it can be checked.
- **No dangerous owner powers:** minting, blacklisting, pausing trading,
  changing taxes, hidden or reclaimable ownership, self-destruct. Powers only
  count while someone still owns the contract. Once ownership is renounced,
  they can't be used.

**All chains:**
- **Top 10 wallets hold 40% or less** of the supply, not counting the trading
  pool itself or burn addresses.

Holder and LP data isn't always available. By default, missing holder or LP
data is noted but doesn't make a token UNVERIFIED. Set `safety.strict_mode:
true` if you want it to.

Each scan checks up to 10 new tokens (`safety.max_checks_per_scan`), highest
momentum first. Results are remembered: 60 minutes for OK, 6 hours for FAIL,
15 minutes for UNVERIFIED. So the first few scans after starting are slower,
while it works through the list.

All thresholds are in the `safety:` section of `config.yaml`.

## Social buzz from Telegram channels (optional)

The scanner can read public Telegram channels and groups that you choose,
and turn mentions into a **social score (0–100)** that feeds the combined
score. It logs in as **your** Telegram account through Telegram's official
API and only reads; it never posts.

**How mentions are counted:**
- **Contract addresses** count fully. A **$TICKER** on its own counts only
  30%, because tickers collide constantly.
- **Shill filtering:** a copy-pasted message counts once however many times
  it's posted, and each person or channel counts once per window.
  (Telegram doesn't reveal account age, so the "new account" filter can't
  apply to Telegram.)
- The score rewards **acceleration** (mentions in the last 30 minutes
  compared with the previous 6 hours) and **breadth** (how many different
  sources). A token that's always talked about doesn't score high just for
  being popular.
- Tokens nobody mentions are scored on momentum and safety alone, so turning
  this on never hides a strong token.

**Setup (about 5 minutes):**
1. Go to <https://my.telegram.org> and log in with your phone number. The
   code arrives in your Telegram app.
2. Click **API development tools** and fill in the form. Any app title and
   short name will do, for example "My Scanner" and "myscanner". Leave the
   URL blank. Click **Create application**.
3. Copy **App api_id** (a number) and **App api_hash** (a long code) into
   `.env`:
   ```
   TELEGRAM_API_ID=1234567
   TELEGRAM_API_HASH=0123456789abcdef0123456789abcdef
   ```
   The api_hash is like a password and **can't be reset**, so never share it.
4. In `config.yaml`, under `telegram_channels:`, add the public channels to
   watch (the part after `t.me/`), one per line:
   ```
   channels:
     - somechannel
     - anotherchannel
   ```
5. Double-click **`telegram-login.bat`**. Enter your phone number with its
   country code, then the code Telegram sends you (and your 2-step password,
   if you have one). It then checks that each channel can be read.
6. Set `telegram_channels.enabled: true` and restart `run.bat`. A **Soc**
   column appears in the table, and alerts show the mention trend.

The login is saved in `data\telegram.session`. Anyone with that file can
use your Telegram account, so don't share it. To log out, delete it.

**Reddit (phase 5) is not included.** Since November 2025, Reddit requires
every new API user, even for personal projects, to apply and be approved by
hand, and small projects are often refused. Per this project's rules we
skip sources that need approval rather than work around them. If Reddit
ever approves you, Reddit support can be added.

## Your trading strategy (paper account)

The scanner follows your trading rules with a **$50 paper account**. Every
alert is a paper trade from that account. **Nothing is ever bought**; the
account shows how your rules would have done.

| Your rule | How the bot applies it |
|---|---|
| Only trade tokens scoring 78+ | A token's combined alert score must be at least 78 (`min_trade_score`) before it becomes a trade. |
| Never lose more than 15% in a day | Before each trade: today's losses + the worst case of open trades + this trade's planned loss must stay within 15% of the balance at midnight. Once losses reach the limit, no new trades until midnight (you get a Telegram notice). |
| Target 5–10% growth a week | Shown in every summary and in the report (weeks start Monday). The bot never forces trades to reach it. |
| Many small wins, mostly low/medium risk | $10 per trade, up to 5 open. Targets by risk rating: **low** +8% / −5%, **medium** +15% / −7%, **high** +25% / −10%. |
| 5 high-risk trades a day, +1 per high-risk win | A daily allowance that resets at midnight and doesn't carry over. |
| Go past the target only when the data strongly supports it | "Runner": at the target, if momentum is still strong, the trade isn't sold. A trailing stop follows the price 8% below its peak, never below the target, for up to 12 hours. |
| Re-enter after taking profit only on a strong setup | After a profit exit, the token needs score 90+, a price above the last exit **and** a new volume spike. |

Ethereum is switched off for this strategy, because its network fees ($1–5
per trade) eat small wins. All numbers are in the `strategy:` section of
`config.yaml`. Set `strategy.enabled: false` to go back to plain alerts.

`report.bat` (or `scanner report`) starts with an **account** section:
balance, today against the loss limit, this week against the 5–10% goal, a
week-by-week table, the high-risk and runner results, and how many days hit
the loss limit.

Honest limits: a stop-loss can't protect against a token collapsing between
two price checks, so a single trade can occasionally lose more than planned.
That's why each trade is only $10.

## Self-learning (the bot improves from its own trades)

After every paper trade closes, the bot **reviews it**:

- how far it went up and down while it was open,
- what it did **after** the exit (the bot keeps watching the price for the
  rest of the 4 hours),
- what went well, what went wrong, and the lesson. For example: "stopped
  out, then climbed to +20% – the stop was inside this coin's normal
  swings", "bought after it was already up 55% in the hour – likely late",
  "dumped within minutes", "nearly hit the target, then reversed", "the
  stop saved us – it fell to −50% afterwards", "kept running after we sold".

You get each review on Telegram when the trade closes, and a **"Today's
lessons"** message after the end-of-day chart.

Every 6 hours it **re-analyses every past trade** and improves itself:

1. **Exits.** For each risk level it replays the real recorded prices of
   past trades with other take-profit / stop-loss pairs (+5% to +30%,
   −3% to −15%). If another pair would clearly have done better (by at
   least 1% per trade, in both the older and the newer half of the trades),
   it moves that level **a few points** toward it. Needs 20 replayable
   trades per risk level first.
2. **Entries.** Trades are grouped by what the token looked like at entry:
   1-hour run-up, 5-minute spike, giant candle, buyer share, volume,
   pool age, liquidity, risk rating, safety, Telegram buzz, chain, time of
   day and score band. A group that keeps losing compared to the other
   trades (12+ trades) makes similar tokens need **extra score points**,
   up to 20, growing 5 points at a time. If the group starts winning, the
   penalty is lifted again.

Every change comes to Telegram with the reason ("🧠 The bot learned
something"), and is kept in the report.

**What learning can never change:** safety checks, the 15% daily loss
limit, the $10 trade size, max open trades, and the 78 minimum score.
Learning can only make the bot *pickier* about entries, never looser.

See what it has learned any time:

- Windows: double-click `review.bat` (add `--retrain` to re-analyse right now)
- Server: `scanner review` (or `scanner learn-now` to re-analyse right now)

Settings are in the `learning:` section of `config.yaml`. Set
`mode: suggest` to have it only *tell* you what it would change, or
`enabled: false` to switch it off.

Honest limits: with few trades, patterns can be luck. That's why it waits
for 12–20 trades, changes in small steps and checks that an improvement
holds in both older and newer trades. Past results never guarantee the
next trade.

## Strategy lab (test setups honestly before using them)

The scanner already saves a snapshot of every token it watches, about every
90 seconds, for 14 days. Every 6 hours the strategy lab replays that
history to find out **which way of trading would actually have made
money**:

1. It rebuilds every moment a token qualified (the same score the bot would
   have given then).
2. It tests every **setup**: minimum score (70, 75, 78, 82, 86, 90) ×
   entry style × exit style.
   - **Entries:** *buy at signal* (what the bot did so far), *wait for a
     pullback* (buy a 3–10% dip from the high within 20 minutes, don't chase
     the spike), *wait for confirmation* (buy 3+ minutes later only if it's
     still above the signal price).
   - **Exits:** *fixed* (from the risk rating) or *volatility* (stop = 2.5×
     the coin's typical 5-minute move, target = 1.6× the stop, so wild coins
     get wider stops).
3. Each signal becomes a simulated $10 trade with the real recorded prices
   after it, the same 4-hour exit rules and estimated fees + slippage.
4. It scores each setup honestly: average per trade **with a 95% range**,
   win rate, profit factor, worst drawdown, and whether it made money in
   each of 4 time periods separately. Verdicts: **PROVEN**, **PROMISING**,
   **UNCLEAR**, **LOSING** or too few trades (30 needed).
5. **Walk-forward check:** for each period it picks the best setup using only
   the data *before* it, then measures that pick on the period it hadn't
   seen. If picking doesn't work on unseen data, no setup is trusted.

In `mode: auto` the live paper trading **switches to the best PROVEN or
PROMISING setup** that passes the walk-forward check, and Telegram tells
you why ("🧪 Strategy lab: switched to …"). If the current setup is clearly
**LOSING** and nothing better has proven itself, **new paper trades pause**
until something does. Your minimum score (78), safety checks, loss limit
and trade size are never loosened: lower scores are tested for information
only.

Also new:
- **Faster exits:** open paper trades are re-priced every 20 seconds between
  scans, so stops and targets are noticed quickly.
- **The lab's watch list:** every token that scores 65+ keeps being priced
  for 4.5 hours, so the lab can see how trades on it would have ended.

See the results any time:

- Server: `scanner lab` (runs it now; `--no-apply` = test only). The first run
  on a full database takes a minute or two.
- Windows: double-click `lab.bat`
- `scanner report` also shows the top setups, and the hourly digest shows the
  setup in use.

Settings: `lab:` in `config.yaml`; the entry and exit styles are under
`strategy: entry:` and `strategy: exits:`. `mode: suggest` makes the lab
only tell you what it would change.

Honest limits: prices are every ~90 seconds in the saved data; trades whose
price data stopped early are left out; Telegram buzz isn't replayed; the
account rules (5 open trades, daily loss limit) are left out so each
setup's own edge is measured. Testing 36 setups means the best one looks
good partly by luck, which is exactly what the walk-forward check guards
against.

## Majors bot (phase 2: a steadier second paper bot)

Memecoins are the hardest place to find an edge, so phase 2 adds a second
**paper-only** bot that trades big, liquid coins (BTC, ETH, SOL, XRP, DOGE,
ADA, LINK, AVAX, LTC, DOT) on **Kraken** prices. Kraken is a US-friendly
exchange. The bot runs on [Freqtrade](https://www.freqtrade.io), a free,
widely used open-source trading engine. It runs next to the memecoin
scanner on your server and reports into the same Telegram digest.

It never places real orders: it runs with `--dry-run`, which removes any
exchange keys, and its settings contain none. It pretends to have $50, holds
at most 3 trades and pays Kraken's real fees.

**Install it once** on the server (about 10 minutes; it adds 2 GB of swap so
the 1 GB server doesn't run out of memory):

```
scanner update
scanner majors-install
```

**Two strategies** (in `majors/strategies/`), both on 1-hour candles:
- **TrendRider** (the default) buys a breakout above the last 20 hours'
  high when the trend is clearly up, trails a stop once it's 6% up, and
  sells when the trend breaks. Stop -8%.
- **DipBuyer** buys sharp dips inside an uptrend (RSI under 35, below the
  lower Bollinger band) and sells on the bounce. Targets +6%, stop -6%.

**Testing them honestly.** Kraken only gives out its latest 30 days of
hourly candles, so the bot saves them every day and builds up its own
history. Once a day (around 4:17 am) it backtests both strategies with
Freqtrade's own backtester on everything saved so far. It tests the whole
period and then each half separately, and compares the result with simply
holding the coins. The grades use the same words as the memecoin lab:
PROVEN (60+ days, profitable in both halves), PROMISING, UNCLEAR, LOSING
or TOO FEW TRADES. The bot doesn't switch strategies by itself; it tells
you, and you decide.

| Command | What it does |
|---|---|
| `scanner majors` | Balance, open trades, recent trades and lab verdicts |
| `scanner majors-test` | Save the latest candles and backtest both strategies now |
| `scanner majors-use DipBuyer` | Trade with a different strategy (restarts it) |
| `scanner majors-status` / `majors-logs` | Is it running? / watch it live |
| `scanner majors-stop` / `majors-start` | Turn it off / on |

The `majors:` section of `config.yaml` only controls what the scanner shows
about it. Expect "TOO FEW TRADES" for the first couple of weeks. A
strategy that can't beat simply holding the coins isn't worth using.

Not built yet, and why:
- **Grid bots** don't fit Freqtrade. The good open-source grid bots
  (Passivbot) trade perpetual futures, which most US residents can't use.
- **Funding-rate arbitrage** also needs perpetual futures. A US-legal route
  needs checking before any code is written.

## Time Machine (replay each trade before taking it)

Before each paper trade, the bot replays it **2,000 times** from the
token's own recent 5-minute candles (up to 24 hours, from GeckoTerminal,
free). Each replay rebuilds the next 4 hours from short runs of real past
candles and checks whether the target or the stop comes first. It also
checks what the same target and stop really did from every past candle in
that window. The alert shows the odds:

> ⏳ Time machine (2,000 replays of 180 candles): target first 52%, stop
> first 31%, neither 17% · avg +2.4% per trade · past 133 starts: target 61, stop 40

With `mode: gate` (the default), a trade whose replays **lose money on
average after costs** is skipped. Pools with less than 2 hours of candles
get no verdict and are **not** skipped. The self-learning layer also tracks
how trades did by Time Machine verdict, so it can tell whether the check
is really helping.

The idea comes from the MIT-licensed "trader-timemachine" skill in
[day-trader-skill](https://github.com/Jakeschincariol/day-trader-skill),
which does this for US stocks; this is a rewrite for 24/7 crypto pools.
Honest limit: it replays the token's last hours. A coin that has only gone
up lately replays mostly green, and a rug pull can do things those hours
never did. It's a filter, not a prediction.

Settings: the `timemachine:` section of `config.yaml` (`mode: info` shows
the odds without ever skipping a trade).

## Starting the paper account over

- Server: `scanner reset-account` (add `--keep-learning` to keep what the bot learned)
- Windows: double-click `reset-account.bat`

The balance goes back to $50. Old trades are **archived, not deleted**, and a
backup of the database is saved first (`data/backup-….db`). They no longer
count toward the balance, the loss limit, the charts, the report (use
`report --all` to include them) or the learner. Without `--keep-learning`,
learned levels and pattern penalties are cleared too, so learning starts
fresh from the new trades.

## Scheduled summaries (Telegram)

On top of instant alerts, the scanner sends regular updates:

- **Hourly digest:** the top 5 tokens right now, with score, safety, 1h/5m
  change, liquidity, risk and a chart link, even if none crossed the alert
  threshold. They're watch-list ideas, not alerts. It also shows **why
  there were no trades**: how many tokens the last scan saw, how many passed
  the filters and safety checks, how many scored 60+ and 78+, and the
  reasons tokens that scored high enough still weren't traded (loss limit,
  learned caution, Time Machine, ...).
- **Paper-trade chart every 2 hours:** an image of today's results. The top
  panel shows your running profit/loss in dollars; the bottom panel shows
  each finished trade as a win (blue) or loss (red). The caption gives net
  P&L, wins and losses, best and worst trade, and the all-time total.
- **End-of-day summary** at 21:00 by your PC's clock.

Change the timing in the `summaries:` section of `config.yaml`. If you want
**only** the hourly digest and no instant alerts, set `alerts.instant: false`.

To get the paper-trade chart right now, run `.\run.bat --send-pnl`. The
latest chart is also saved as `reports\latest-pnl.png`.

## Keeping it running

The scanner only works while `run.bat` is open and the computer is awake.
Alerts, digests and paper trades all pause when it isn't.

**On your laptop** (plugged in):
1. Press Start, type **Power, sleep and battery settings**, and open it.
   Under **Screen, sleep & hibernate timeouts**, set **"When plugged in, put
   my device to sleep after"** to **Never**. The screen turning off is fine.
2. Press Start, type **Control Panel**, and go to **Hardware and Sound**,
   then **Power Options**, then **Choose what closing the lid does**. Set
   **When I close the lid / Plugged in** to **Do nothing**. Now you can
   close the lid and it keeps running.
3. Optional: start it automatically when you log in. See **Start
   automatically with Windows** below.

**24/7 without your laptop:** run it on a cloud server. See **Running on a
cloud server** below.

## Running on a cloud server (24/7)

A small Linux server (about $4–6/month) runs the scanner around the clock,
restarts it automatically after crashes or reboots, and doesn't need your
laptop at all.

1. **Create the server.** Any provider works; DigitalOcean is the simplest.
   Create a "Droplet" with **Ubuntu 24.04**, the cheapest **1 GB RAM**
   plan, and a region near you.
2. **Open its console.** In DigitalOcean, click the droplet, then
   **Access**, then **Launch Droplet Console**. A terminal opens in your
   browser.
3. **Install.** Paste this in one line, with your own timezone at the end
   (for example America/Chicago, Europe/London or Asia/Manila):
   ```
   curl -fsSL https://raw.githubusercontent.com/henryGitHu/Fomo-/claude/bot-spec-phase-1-y38wxm/deploy/install.sh | bash -s -- America/New_York
   ```
4. **Add your secrets.** Run `scanner edit-env` and fill in
   `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID`, the same values as in your
   PC's `.env`. Save with Ctrl+O, then Enter, and exit with Ctrl+X.
5. Run `scanner test-alert` to check that a message reaches your phone.
6. Run `scanner start`. It now runs 24/7.
7. **Stop the copy on your PC**, otherwise you'll get every alert twice.

**Everyday commands** (type `scanner` to see them all):

| Command | What it does |
|---|---|
| `scanner status` | Is it running? |
| `scanner logs` | Watch it live (Ctrl+C stops watching; the scanner keeps running) |
| `scanner report` | Paper-trading report |
| `scanner review` | What the bot has learned + the latest trade reviews |
| `scanner learn-now` | Re-analyse every trade right now |
| `scanner reset-account` | Start the paper account over at $50 |
| `scanner lab` | Strategy lab: test every setup on saved data now |
| `scanner majors-install` | Install the phase 2 majors paper bot (see "Majors bot") |
| `scanner majors` | Majors paper bot: balance and trades |
| `scanner edit-config` | Change settings, then restart automatically |
| `scanner telegram-login` | One-time login for Telegram channel reading |
| `scanner update` | Get the latest version |

Notes:
- The server starts with fresh paper-trading history. Your PC's history
  stays in `C:\CryptoScanner\data`.
- The end-of-day summary uses the server's clock, which is the timezone you
  gave the installer.
- Cloud servers share internet addresses with other users, so free data
  sites may rate-limit them a little more. If you see rate-limit warnings,
  lower that source's `requests_per_minute` with `scanner edit-config`.

## Paper trading and the report

Every alert, including `--dry-run` alerts, is tracked automatically while
`run.bat` is running:
- It records the price at **+5 min, +15 min, +60 min and +4 hours**.
- It simulates the suggested trade. If the price reaches the take-profit
  first, it's a win at +15%. If it reaches the stop-loss first, it's a loss
  at the price seen, which can be worse than −8% if the price gapped down.
  If neither happens within 4 hours, the trade closes at the 4-hour price.
- The estimated fees and slippage from the alert are subtracted, so results
  are **net**.

**Double-click `report.bat`** at any time to see:
- the alert count, win rate, average and median net return, best and worst
  trade, and the total if you had taken every suggestion
- the average price move at +5m, +15m, +60m and +4h
- performance **by chain, by score band, by risk level and by signal**

Options, typed after the name in PowerShell: `.\report.bat --days 7` shows
only the last week, and `.\report.bat --live-only` leaves out dry-run alerts.

**How to use it:** wait for at least 30–50 finished trades. A handful proves
nothing either way. Then look for patterns. For example, if the 70–79 score
band loses but 80+ wins, raise `alerts.score_threshold` to 80. If a chain or
signal keeps losing, turn it down or off.

Honest limits: prices are sampled about every 90 seconds, so very fast
spikes can be missed. Results only build up while `run.bat` is running. And
past results don't guarantee future ones.

## Changing settings

Every setting is in **`config.yaml`**, and each one has a plain-English
comment explaining it. Open the file in Notepad, change a value, save it,
then restart `run.bat`.

Common changes:

- **Stop watching a chain:** set its `enabled:` to `false`.
- **Add a chain:** copy one of the chain blocks and fill in the IDs that
  DexScreener and GeckoTerminal use in their web addresses. For example,
  Polygon is `polygon` on DexScreener and `polygon_pos` on GeckoTerminal,
  with `type: evm`.
- **Stricter or looser filters:** change the values under `filters:`.
- **Show more rows:** change `display.top_n`.

If you make a mistake in the file, the scanner stops at startup and tells
you which setting to fix, in plain English.

Secrets such as bot tokens go in **`.env`**, never in `config.yaml`.

## Where things are stored

- `data/scanner.db` holds all snapshots. It's a SQLite file; DB Browser for
  SQLite can open it if you want to look inside. Snapshots older than 14 days
  are deleted automatically.
- `logs/scanner.log` records what happened and any errors. When the log gets
  large it rotates, and only a few old copies are kept.

## Data sources and limits

Both sources are free, need no key, and are used only through their official
public APIs. The scanner spaces out its requests so it stays under each
limit, and backs off if a source asks it to slow down.

| Source | What we use | Published limit | We use |
|---|---|---|---|
| DexScreener | Boosted tokens, new token profiles, pair data | 60/min (lists), 300/min (pairs) | 50 and 250/min |
| GeckoTerminal | Trending pools and new pools, per chain | 30/min published (stricter in practice) | 10/min |
| RugCheck | Solana token safety report | not published | 15/min |
| Solana public RPC | Mint/freeze authority (backup only) | 100 per 10s | 30/min |
| GoPlus | EVM contract security | 30/min | 20/min |
| honeypot.is | EVM buy/sell simulation | not published | 20/min |

A full scan takes roughly 30–60 seconds, and most of that is waiting to stay
under the free rate limits.

## Start automatically with Windows (optional)

1. Press Start, type **Task Scheduler**, and open it.
2. Click **Create Basic Task...** and name it "Crypto Scanner".
3. For the trigger, choose **When I log on**.
4. For the action, choose **Start a program**. Browse to `run.bat` in this
   folder, and set **Start in** to this folder, for example `C:\CryptoScanner`.
5. Finish. The scanner window will open every time you log in.

## For the curious: running the tests

```
.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.venv\Scripts\python.exe -m pytest
```
