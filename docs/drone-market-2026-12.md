# Security drones: market and regulation notes (December 2026)

Purpose: decide what "the best property-protection drone" would mean for Sentinel, and what it must never be. Research only; nothing here is built, bought or flown. Market facts come from press and vendor pages found on 2026-12-11 and are dated; check them again before using them in anything sold. Prices are as reported by those sources, not quotes.

## What Sentinel's drone is not

Sentinel's drone never acts against a person: no spray, stun device, projectile, dropped object, net, chase or blocking. This is already a product boundary (CLAUDE.md boundary 7: the aircraft stays at least `drone.safety.person_standoff_m`, default 30 m, from any reported person and never targets one). It is also where the law sits:

- **United States:** section 363 of the FAA Reauthorization Act of 2018 prohibits operating a drone equipped with a dangerous weapon without FAA authorization; civil penalties up to $25,000 per violation, and state and federal weapons laws apply on top ([FAA](https://www.faa.gov/newsroom/drones-and-weapons-dangerous-mix)).
- **Canada:** devices that incapacitate a person by discharging gas or spray, and conducted-energy weapons, are prohibited weapons/firearms under the Criminal Code's regulations; using one remotely is still assault. (Not checked against the regulation text in this pass; confirm with a lawyer before quoting.)
- **Commercially:** no insurer, retailer or alarm-monitoring partner will carry an aircraft that applies force to people, and one misidentified visitor ends the company.

"Self-defence" for Sentinel therefore means **verification and evidence**: getting eyes on a location quickly and safely, so a person can decide what to do.

## Who sells what

| Product | What it is | Status and price (as reported) |
| --- | --- | --- |
| Ring Drone Cam (Amazon) | Indoor drone with dock; patrols one floor; flies to the spot when a Ring sensor trips; 8 min flight; 2K camera | Announced Nov 2026 at US$249.99, shipping planned 2027-01-27; routes and schedules need a subscription ([TechCrunch](https://techcrunch.com/2026/11/10/ring-known-for-its-doorbell-cameras-launches-a-home-security-drone-and-an-enterprise-security-robot/), [PetaPixel](https://petapixel.com/2026/11/10/rings-ai-powered-drone-automatically-patrols-inside-your-home/), [Fox News](https://www.foxnews.com/tech/ring-drone-cam-patrol-home-250.amp)) |
| Sunflower Labs Beehive / Bee | Outdoor dock + drone + garden motion sensors, aimed at estates | Shipping in North America and elsewhere; quote-based (third-party estimates about US$10–15k, or a lease); install 8–12 weeks ([Sunflower Labs](https://sunflower-labs.com/), [Drone U](https://www.thedroneu.com/blog/drone-in-the-box-systems/)) |
| GEO-SWARM, Kvaero | Consumer outdoor drone-in-a-box concepts | Pre-order / announced, not shipping ([GEO-SWARM](https://store.geodnet.com/products/geo-swarm-fully-automated-home-security-drone), [Kvaero](https://kvaero.com/)) |
| Skydio Dock, Percepto, Asylon, Nightingale | Enterprise drone-in-a-box for sites and infrastructure | Enterprise sales, regulatory waivers per site ([asmag](https://www.asmag.com/showpost/35521.aspx), [Dronehub](https://dronehub.ai/blog/drone-in-a-box-cost-2026)) |

What this says:

- **Indoors, Ring will own the low end.** Sentinel should not compete with a US$250 indoor drone.
- **Outdoors, homes and small businesses are nearly empty.** Sunflower serves estates at estate prices; the rest are enterprise or unshipped.
- **Everyone else is cloud-first.** Ring keeps video keys for up to 24 h for some features. Sentinel's local processing and privacy defaults are a real difference, not a slogan.
- **Nobody sells fixed cameras and a drone as one reasoning system** outside Ring's indoor ecosystem. Sentinel already correlates cameras into incidents and hands the drone a located request; that is the product.

## Regulation shapes the market (Canada)

Since 2025-11-04, Canada allows **lower-risk BVLOS** without a special certificate under the Level 1 Complex framework: a pilot certificate (exam, 20 h ground school, flight review), an RPAS Operator Certificate, uncontrolled airspace, at or below 122 m, and reported distances from populated areas of about 1 km. Anything else beyond visual line of sight still needs an SFOC ([Miller Thomson](https://www.millerthomson.com/en/insights/transportation-and-logistics/navigating-canadas-new-legal-landscape-drones/), [RPAS Centre](https://rpascentre.com/resources/bvlos-drone-rules-in-canada-what-changed/), [Unmanned Airspace](https://www.unmannedairspace.info/uncategorized/canada-announces-new-drone-rules-effective-from-november-4/)). These are secondary sources; check CARs Part IX before relying on the figures.

Consequences:

1. **Suburban homes: within sight only.** A person approves and a pilot watches the aircraft. That matches Sentinel's propose mode as built.
2. **Rural properties, farms and acreages: the realistic beyond-sight market** once the operator is certified, and the same customer as FLAME. Start the drone product there.
3. **Neighbours' privacy** is the other limit: the geofence keeps the aircraft over the owner's property, and drone video never feeds zone rules.

## What "best" means, measurably

| Measure | Why it matters | How Sentinel would measure it |
| --- | --- | --- |
| Alert to live video over the spot | The number an owner feels | From incident time to first proven-live frame over the point (`drone/observation` coverage), on real flights |
| Night picture | Most incidents are at night | Thermal (Sentinel Thermal) vs low-light visible on the same scene, judged by whether a person can tell what happened |
| Launches nobody needed | Trust and noise | Inspections approved vs useful, from incident feedback |
| Never unsafe | Sellability | Standoff, geofence, lockout and flight-health checks hold on real hardware; zero exceptions in flight logs |
| Honest status | Boundary 10 and 11 | Never "returning home" without navigation; coverage only from proven-live frames |

Possible legal deterrence (not built; needs an owner decision recorded in CLAUDE.md before any work): spotlight, speaker message ("This area is being recorded") or siren, operator-triggered only, from outside the standoff, checked against local noise bylaws.

## Order of work

1. Finish the camera product's Phase 1 (real cameras, 7-day soak). The drone depends on trustworthy incidents.
2. Sentinel Lite bench purchase and propeller-off bench test (`docs/drone-lite-cost.md`, `docs/drone-bench-testing.md`).
3. Supervised within-sight flights: measure alert-to-video, night picture, endurance.
4. Rural pilot properties; pilot certification for lower-risk BVLOS if the pilots show value.
5. Then decide the flagship (probably Thermal) from those measurements.
