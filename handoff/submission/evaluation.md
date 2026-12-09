# Evaluation and operating cost

## Factory results

The submission build reran both 25-day practice scenarios. Each planner started from a fresh reset. The full planner used deterministic fallback extraction and automatic approval for reproducibility. Human review and approval were exercised separately in the browser rehearsal. The live run on an unseen scenario remains pending.

| Scenario | Planner | Total cost | On-time delivery | Simulator material shortage events |
| --- | --- | ---: | ---: | ---: |
| Practice 1 | Baseline | RM 60,669 | 32.8% | 18 |
| Practice 1 | Full planner | RM 49,621 | 50.0% | 0 |
| Practice 2 | Baseline | RM 63,310 | 61.3% | 2 |
| Practice 2 | Full planner | RM 42,375 | 54.8% | 0 |

Total cost fell by 18.2% in Practice 1 and 33.1% in Practice 2. Practice 2 on-time delivery fell by 6.5 percentage points while total late penalties fell from RM 62,250 to RM 23,300. Expedite spend rose to RM 17,472. Both full-planner runs had zero invalid plan days. Simulator shortage events count submitted runs cut by unavailable materials. The dashboard can still warn about shortages that caused work to be deferred.

## Correctness, speed and load

| Check | Observation |
| --- | --- |
| Automated regression suite | 51 passing tests covering production, replenishment, outlook, revision handling, authorization and AI extraction. |
| Seven-message parsing sample | Rules fallback recovered 15 of 25 labeled fields. Live GPT-6 Luna initially recovered 23 of 25. After correcting the supplier promised-day prompt, the same sample recovered 25 of 25 with no unexpected planning facts. |
| Parsing limitations | The two initial model errors concerned the supplier promised-arrival window. Missing fields in the rules run came from breakdown and yield messages. The revised score measures the same development sample. |
| Browser practice rehearsal | Day 6 S2 event to verified dashboard revision in 0.33 s with rules fallback. The planner approved revision 2 and the simulator advanced once. |
| Live model browser observation | The earlier GPT-6 Luna S2 event took 3.43 s to a visible, verified revision. |
| Authenticated localhost load | 24 viewer sessions received a verified revision after six events. The slowest took 0.954 s. Two concurrent planner approvals produced one acceptance and one conflict. The test used a simulated provider timeout. |
| Live station-tool observation | With an 8 s extraction budget, a fictional reflow-oven message produced one station tool call, resolved to S2 and extracted facts in 2.944 s. An earlier 6 s attempt timed out before returning facts. |

The replan target is **10 seconds from event receipt to a verified draft visible to the planner**. Browser timings exclude time taken by the human approver. The localhost load measurement ends at the verified HTTP state. The [hand-in guide](../../HAND_IN.md#reproduce-the-checks) lists the commands to reproduce the checks.

## Model spend estimate

GPT-6 Luna standard uncached rates are **USD 0.10 per million input tokens** and **USD 0.50 per million output tokens**. The seven-message sample without tool calls used 6,101 input and 1,044 output tokens, about **USD 0.00113 total**. One successful tool-assisted message used 2,158 input and 196 output tokens across two requests, about **USD 0.000314 for that message**. [OpenAI GPT-6 Luna pricing](https://developers.openai.com/api/docs/models/gpt-6-luna#pricing)

| Period | Message volume | Estimate using the no-tool sample mean | Illustration with a 10% lookup share |
| --- | ---: | ---: | ---: |
| Practice 1 working day | 0.56 average | USD 0.000091 | USD 0.000099 |
| Practice 1 scenario | 14 over 25 days | USD 0.002264 | USD 0.002477 |
| Practice 2 working day | 0.76 average | USD 0.000123 | USD 0.000134 |
| Practice 2 scenario | 19 over 25 days | USD 0.003073 | USD 0.003362 |
| Production month | 20 per day × 22 days | USD 0.071161 | USD 0.077852 |

The lookup-share column is a sensitivity estimate based on one measured tool-assisted message and an assumed mix. Message length, lookup frequency and retries affect spend. Model costs are reported separately from the simulator’s factory score.
