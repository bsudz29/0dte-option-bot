# Indicator attribution

`src/zero_dte/indicator.py` adapts the calculation logic of **Bias Dashboard (Mark)**,
by **sylvarocks**, from the Pine Script source supplied by the user.

Original: https://www.tradingview.com/script/bQVXgA2S-Bias-Dashboard-Mark/

The supplied source contains no alternative license declaration. TradingView documents
MPL-2.0 as its default license for open-source scripts:
https://www.tradingview.com/pine-script-docs/writing/publishing/

The adapted calculation file is covered by the Mozilla Public License 2.0. Obtain the
license text at https://mozilla.org/MPL/2.0/. Keep this notice and that file's license
header with copies. TradingView's additional script-publication rules apply if an
adapted Pine script is later published on TradingView; this project does not do that.

Changes: incremental Python execution, typed outputs, serialization/recovery, and
completed-candle evaluation for LIVE mode. Snapshot modes and the original table
rendering are not included. The original author does not endorse this bot.

Other dependencies retain their respective licenses in their distributed packages.
