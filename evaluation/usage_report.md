# Token usage and cost report

Run: final full-dataset run that produced `output.csv` (500 requests).

| Provider / model | Calls | Input tokens | Output tokens | Cache-read | Cache-write | Est. cost (USD) |
|---|---|---|---|---|---|---|
| google/gemini-3.1-flash-lite | 629 | 2527579 | 623118 | 2088938 | 0 | 1.6188 |
| google/gemini-3.5-flash-lite | 524 | 2161908 | 210712 | 1768006 | 0 | 1.2284 |
| google/gemini-3.8-flash | 4 | 13866 | 4012 | 23077 | 0 | 0.0272 |
| google/gemma-4-31b-it | 83 | 366240 | 111055 | 96222 | 0 | 0.1230 |
| google/gemini-4-hydrogen | 20 | 109547 | 22246 | 14421 | 0 | 0.3333 |
| google/gemma-4-26b-a4b-it | 38 | 212484 | 84667 | 54359 | 0 | 0.0835 |

- Total model calls: 1298
- Total tokens: 10492457 (input incl. cache 9436647, output 1055810)
- Average tokens per request: 20985
- Estimated total cost: $3.4142
- Estimated cost per request: $0.00683

Cache-read tokens are billed at 0.1x and cache-write at 1.25x of the input price in this estimate.
