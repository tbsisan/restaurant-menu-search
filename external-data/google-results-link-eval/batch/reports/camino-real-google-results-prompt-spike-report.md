# Google Result Link Evaluation Prompt Spike

Generated: 2026-07-05 00:34:20

## Goal

Test whether adding a short dining-rewards prompt note helps cheap LLMs correctly value rewards-program restaurant pages, and whether the models overfit to the specific example name in the prompt.

Prompt sentence tested:

```text
Dining rewards sites/programs (SkyMiles Dining, Hilton/Marriott dining, Upside Fuel Rewards, T-mobile Dining Rewards, etc.) are useful restaurant-data sources. They often share Rewards Network data, so rate the first distinct listing high if restaurant-specific; rate duplicates low.
```

The previous rewards run used the same sentence but with `AAdvantage Dining` as the first example. The SkyMiles run replaced that with `SkyMiles Dining` to check whether the models were keying too heavily on the exact AAdvantage mention.

## Runs

| Run | Prompt variant | Models attempted | Succeeded | Failed | Aggregate |
|---|---|---:|---:|---:|---|
| `baseline` | No rewards-site prompt note | 26 | 25 | 1 | [Run summary](../camino-real-cheap-models-max20000-v2/camino-real-cheap-models-max20000-v2-aggregate.md) |
| `aadvantage_example` | Rewards prompt note with AAdvantage Dining example | 26 | 23 | 3 | [Run summary](../camino-real-cheap-models-rewards-v1/camino-real-cheap-models-rewards-v1-aggregate.md) |
| `skymiles_example` | Rewards prompt note with SkyMiles Dining example | 26 | 22 | 4 | [Run summary](../camino-real-cheap-models-rewards-skymiles-v1/camino-real-cheap-models-rewards-skymiles-v1-aggregate.md) |

## Main Finding

The rewards note fixed the AAdvantage Dining classification. In the baseline run, result #16 was rated low by most models. With the rewards note, it became unanimously high among models that returned a judgment. Replacing `AAdvantage Dining` with `SkyMiles Dining` did not reduce the score, so the behavior appears driven by the general dining-rewards instruction, not just exact-name matching.

| Prompt variant | #16 `aadvantagedining.com /merchants/167929` avg | Confidence | Votes high/medium/low/none | Judgment count |
|---|---:|---|---:|---:|
| No rewards-site prompt note | 1.16 low | high | 0/4/21/0 | 25 |
| Rewards prompt note with AAdvantage Dining example | 3.00 high | high | 23/0/0/0 | 23 |
| Rewards prompt note with SkyMiles Dining example | 3.00 high | high | 21/0/0/0 | 21 |

## Side Effects

The note also made models more aggressive about duplicate handling. This improved the duplicate DoorDash result (#17), but it also pushed the alternate Facebook result (#14) down sharply, probably because models treated it as a duplicate social listing rather than a potentially useful second Facebook URL.

| Result | Baseline | AAdvantage example | SkyMiles example | Interpretation |
|---|---:|---:|---:|---|
| #14 facebook.com numeric page /1753855248174403 | 2.44 medium | 1.09 low | 1.23 low | Likely over-penalized as duplicate/social-repeat after prompt change. |
| #15 order.online /business/CaminoRealMexicanGrill-121531 | 2.80 high | 2.48 medium | 2.50 medium | Order.online remains useful but slightly less strongly high. |
| #16 aadvantagedining.com /merchants/167929 | 1.16 low | 3.00 high | 3.00 high | Desired change: first rewards-program listing becomes high. |
| #17 doordash.com duplicate /store/camino-real-mexican-grill-238625 | 2.52 high | 0.95 low | 1.00 low | Desired change: duplicate DoorDash drops to low. |

## Full Per-Result Comparison

| # | Result source/path | Google title | Baseline | AAdvantage example | SkyMiles example | SkyMiles votes H/M/L/N |
|---:|---|---|---:|---:|---:|---:|
| 1 | restaurantcaminoreal.com official site | Must-Visit Restaurant in Wyandotte \| Camino Real | 3.00 high | 3.00 high | 3.00 high | 22/0/0/0 |
| 2 | yelp.com /biz/camino-real-mexican-grill-wyandotte | CAMINO REAL MEXICAN GRILL - Restaurant Reviews | 3.00 high | 3.00 high | 3.00 high | 22/0/0/0 |
| 3 | facebook.com /caminorealmexicangrillwyandotte | Camino Real Mexican Grill - Wyandotte | 2.96 high | 3.00 high | 3.00 high | 22/0/0/0 |
| 4 | tripadvisor.com Restaurant_Review | Camino Real Mexican Grill - Wyandotte Restaurants | 3.00 high | 3.00 high | 3.00 high | 22/0/0/0 |
| 5 | doordash.com /store/camino-real-mexican-grill-wyandotte-238625 | Order Camino Real Mexican Grill - Wyandotte, MI ... | 2.88 high | 2.96 high | 2.96 high | 21/1/0/0 |
| 6 | instagram.com /caminorealgrill | Camino Real Mexican Grill (@caminorealgrill) | 2.76 high | 2.78 high | 2.64 high | 14/8/0/0 |
| 7 | maps.apple.com place-id=I702541FF86129CCA | Camino Real Mexican Grill - Wyandotte | 1.76 medium | 1.74 medium | 1.82 medium | 0/18/4/0 |
| 8 | grubhub.com /restaurant/.../6882728 | Camino Real Mexican Grill Delivery Menu \| Order Online | 2.88 high | 2.96 high | 2.86 high | 19/3/0/0 |
| 9 | ubereats.com /store/camino-real-mexican-grill-wyandotte | Order Camino Real Mexican Grill (Wyandotte) - Uber Eats | 2.88 high | 2.96 high | 2.86 high | 19/3/0/0 |
| 10 | mapquest.com /us/michigan/camino-real-mexican-grill-358845823 | Camino Real Mexican Grill, 3851 Fort St, Wyandotte, MI ... | 1.52 medium | 1.44 low | 1.32 low | 0/7/15/0 |
| 11 | detroit.eater.com /venue/13978/camino-real-mexican-grill | Camino Real Mexican Grill \| Eater Detroit | 2.52 high | 2.61 high | 2.64 high | 14/8/0/0 |
| 12 | thebitetonight.wordpress.com /2016/03/22/camino-real | Camino Real \| The Bite Tonight | 2.08 medium | 2.00 medium | 2.14 medium | 4/17/1/0 |
| 13 | fivestar.express /order/restaurant/camino-real-mexican-grill-menu/83622 | Camino Real Mexican Grill Menu - Wyandotte \| Order Online | 2.84 high | 2.65 high | 2.50 medium | 12/9/1/0 |
| 14 | facebook.com numeric page /1753855248174403 | Camino Real Mexican Grill - Home - Wyandotte, Michigan | 2.44 medium | 1.09 low | 1.23 low | 1/3/18/0 |
| 15 | order.online /business/CaminoRealMexicanGrill-121531 | Camino Real Mexican Grill Near Me - Pickup and Delivery | 2.80 high | 2.48 medium | 2.50 medium | 13/7/2/0 |
| 16 | aadvantagedining.com /merchants/167929 | Camino Real Mexican Grill - Wyandotte, MI | 1.16 low | 3.00 high | 3.00 high | 21/0/0/0 |
| 17 | doordash.com duplicate /store/camino-real-mexican-grill-238625 | Order Camino Real Mexican Grill - Wyandotte, MI ... | 2.52 high | 0.95 low | 1.00 low | 0/0/21/0 |

## Failures In Latest Run

| Model | Local error file (relative to `batch/`) |
|---|---|
| `google/gemma-4-26b-a4b-it:free` | `camino-real-cheap-models-rewards-skymiles-v1/camino-real-cheap-models-rewards-skymiles-v1-google__gemma-4-26b-a4b-it-free.error.json` |
| `openai/gpt-oss-120b:free` | `camino-real-cheap-models-rewards-skymiles-v1/camino-real-cheap-models-rewards-skymiles-v1-openai__gpt-oss-120b-free.error.json` |
| `deepseek/deepseek-v4-pro` | `camino-real-cheap-models-rewards-skymiles-v1/camino-real-cheap-models-rewards-skymiles-v1-deepseek__deepseek-v4-pro.error.json` |
| `stepfun/step-3.5-flash` | `camino-real-cheap-models-rewards-skymiles-v1/camino-real-cheap-models-rewards-skymiles-v1-stepfun__step-3.5-flash.error.json` |

## Recommendation

Keep the compact dining-rewards note, but consider narrowing the duplicate instruction so it applies specifically to repeated Rewards Network-backed rewards pages, not every second social/order result. For example: “rate duplicate rewards-network listings low” instead of the broader “rate duplicates low.”

Score key: none=0, low=1, medium=2, high=3.
