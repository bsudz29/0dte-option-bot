# Estimated delta and implied volatility

For a selected contract, the bot estimates the annualized volatility that reproduces the quoted bid/ask midpoint in a European Black–Scholes–Merton model. It computes signed spot delta at that volatility. An IV of `0.25` means 25% annualized volatility. A put delta of `-0.35` means the modeled option premium falls by about $0.35 per share for a small $1 increase in the underlying, holding volatility and other inputs fixed. [Model and delta formulas](https://www.columbia.edu/~mh2078/FoundationsFE/BlackScholes.pdf)

## Inputs and assumptions

- Spot is the underlying's completed signal-candle close. The option midpoint is in dollars per share. The two prices can have different observation times.
- Time to maturity is actual elapsed seconds from valuation to the expiration session's scheduled close, divided by 31,536,000 (ACT/365F). An early close shortens that interval.
- The defaults use a zero continuously compounded risk-free rate and a zero continuous dividend yield. The model holds volatility constant and assumes European exercise. The early-exercise feature of U.S. equity and ETF options can affect the comparison with market prices. [Options Industry Council model guide](https://prd-web.optionseducation.org/advancedconcepts/black-scholes-formula)
- These fields are for research. Contract selection, order ranking, sizing, and entry and exit rules operate independently.

## When a value is unavailable

The estimator returns null for both IV and delta and records a reason if the inputs cannot support an estimate. It requires positive finite prices, valid timestamps, at least one minute before maturity, and a midpoint within the discounted European price bounds. For penny-quoted options, time value of half a cent or less above the model's lower bound provides insufficient price resolution to estimate IV reliably.

Bisection searches annualized volatility up to 500%. The estimate must both converge in volatility and reproduce the midpoint to the solver's price tolerance. An out-of-range volatility or a failed convergence check produces an unavailable result. A successful fit describes the quote under these assumptions. In the last hours of a session, changing the midpoint by a cent or moving the underlying can materially change the estimate.
