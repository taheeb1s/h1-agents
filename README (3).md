# Eight-agent Hyperliquid bot

Not financial advice. The entry rules are a sensible starting point, not a proven way to make money.

## 1. Paper trade first (no wallet needed)
    python3 -m pip install -r requirements.txt
    python3 test_bot.py
    python3 run.py
It asks how much you are OK losing, then watches real prices with pretend money.
The first 5 minutes only collect trades. Many hours without a trade is normal.

## 2. Make the trade-only API wallet
Hyperliquid's terms exclude anyone living or located in the US or Ontario, and sanctioned places,
and prohibit VPNs to get around that. If that is you, stay in paper mode.

1. Use a Hyperliquid account with nothing else on it, holding only what this bot may use.
2. Type app.hyperliquid.xyz/API into the browser yourself. Fake copies of the site exist.
3. Connect your main wallet, enter a name such as `agents`, and click Generate.
4. Click Authorize API Wallet and set the valid days (180 is the most; 30 is safer).
5. Copy the private key shown. It is shown once.
6. Click Authorize and sign with your main wallet.
7. Copy `env.example` to a file named `.env`. Set HL_ACCOUNT to your MAIN public address
   and HL_API_KEY to the API wallet's private key.

Never put your main wallet's key or seed phrase in this folder, and never paste any key into a chat.
The bot refuses to start with a key that is not an API wallet approved by your account.
An API wallet cannot withdraw, but a stolen one can still lose your money through bad trades.
To cut it off, click Remove on the same page.

## 3. Test exchange, then real money
    python3 run.py --testnet     # needs its own API wallet from app.hyperliquid-testnet.xyz/API
    python3 run.py --live        # asks your loss limit, then makes you type TRADE LIVE

## Stopping
Ctrl+C stops the bot. A live stop stays on Hyperliquid; the profit target and time limit do not.
`python3 run.py --live --close` closes the bot's position. `--new-limit` sets a new loss limit.
Run only one copy at a time.

## When it trades
Trend, book and flow must all point the same way, and funding must not be strongly against it.
Exits: the stop, 2x the planned loss in profit, or 8 hours. All numbers are in `settings.py`.
Every trade's reason is in `journal_<mode>.jsonl`, written before the order is sent.

## Limits
- Entry and stop go out in one signed request. The bot then checks the stop is really there;
  if it cannot confirm it, it closes the position.
- Stops can fill worse than planned in a fast market, so losses can pass your limit.
- Paper results leave out funding payments, and paper stops only work while the bot runs.
