# Fuel Route Planner — Core Understanding

## What it does

Given an origin and destination, the API returns the optimal fuel stops for a long-haul truck route, minimising total fuel cost based on live station prices within a 50-mile corridor of the route.

---

## Architecture

```
POST /api/v1/route-fuel/
        │
        ▼
  RouteFuelView  (api/views.py)
        │
        ▼
  plan_route()   (api/route_service.py)
     │    │    │
     │    │    └─ 3. _find_fuel_stops()  ← pure in-memory
     │    └─────── 2. _get_route()       ← ORS Directions API (1 POST)
     └──────────── 1. _geocode() × 2    ← ORS Geocoding API (2 GET, parallel)
                                              ↑
                              station_index  (api/station_index.py)
                              KD-Tree loaded once at startup from fuel_prices.csv
```

No database writes. No models in use. Everything is stateless + cached.

---

## The Data Layer

**File:** `fuel_prices.csv` — 8,152 rows, 7 columns

| Column | Purpose |
|---|---|
| OPIS Truckstop ID | De-duplication key |
| Truckstop Name | Display |
| Address / City / State | Location info |
| Retail Price | Diesel price per gallon |

**Coordinate assignment (`station_index.py`):**  
The CSV has no lat/lng. Instead, each station gets coordinates by:
1. Looking up the US state centroid from a hardcoded table
2. Adding a deterministic jitter derived from `md5(city + name)` — so stations in the same state spread within a ~±140-mile radius rather than stacking on one point

This is a pragmatic approximation. A production system would geocode against a PostGIS table or a real geocoding service.

---

## The Station Index (KD-Tree)

**File:** `api/station_index.py`

```
AppConfig.ready()
    └─ station_index.load(fuel_prices.csv)
           │
           ├─ Deduplicates by OPIS ID (keep cheapest price)
           ├─ Assigns lat/lng (state centroid + jitter)
           └─ Builds scipy KDTree on (lat, lng) radians
                    ↓
       cheapest_near_point(lat, lng, radius_miles)
           └─ KDTree.query_ball_point()  → O(log N) lookup
```

The index is built **once at server startup** and held in memory. Every request hits the same singleton. KD-Tree spatial queries with 8k nodes are sub-millisecond.

---

## The Service Pipeline (`route_service.py`)

### Step 1 — Geocode (parallel)
Two `GET` requests to `https://api.openrouteservice.org/geocode/search` run concurrently via `ThreadPoolExecutor`. Returns `{lat, lng, label}` for each city string.

### Step 2 — Route
One `POST` to `https://api.openrouteservice.org/v2/directions/driving-car/geojson`.  
Returns distance (metres → miles), duration (seconds), and a GeoJSON LineString with thousands of coordinate points.

**Downsample:** ORS returns ~18k points for NY→LA even with simplification enabled. Before fuel search, the route is thinned to **one point per 5 miles** — the 50-mile station corridor makes finer resolution pointless, and this cuts the search from 18k to ~560 points.

### Step 3 — Fuel Optimisation (greedy, in-memory)

```
Assumptions baked in:
  VEHICLE_RANGE_MILES  = 500   (full tank)
  FUEL_EFFICIENCY_MPG  = 10    (10 mpg truck)
  REFUEL_TRIGGER_MILES = 400   (look for fuel when 100 miles used)
  CORRIDOR_RADIUS_MILES = 50   (station search radius around route)
```

**Algorithm:**
1. Walk route points, accumulate `miles_since_refuel`
2. When `remaining_range ≤ 400`, scan a lookahead window up to where the tank would empty
3. For each candidate waypoint (every 5 miles in the window), call `cheapest_near_point()`
4. Pick the globally cheapest station found across all candidates
5. Record the stop, reset `miles_since_refuel = 0`, continue walking

This is a **greedy / forward-looking** approach, not true dynamic programming. It sacrifices global optimality for simplicity and speed.

---

## Caching

Results are stored in Django's in-process `LocMemCache` with a 1-hour TTL:
```
cache_key = "route:{origin}:{destination}"
```

A cache hit skips all three external steps and returns in < 1ms. The `CacheKeyWarning` in logs is harmless — it only matters if you swap to Memcached (the key contains spaces/colons).

---

## Response Shape

```json
{
  "origin":      { "label", "lat", "lng" },
  "destination": { "label", "lat", "lng" },
  "route_summary": {
    "total_distance_miles",
    "estimated_duration_hours",
    "total_fuel_cost_usd",
    "total_gallons_used",
    "number_of_fuel_stops"
  },
  "fuel_stops": [
    {
      "name", "address", "city", "state",
      "price_per_gallon",
      "gallons_purchased",
      "cost_at_stop",
      "distance_from_start_miles",
      "lat", "lng"
    }
  ],
  "route_polyline": [[lat, lng], ...],   // every 10th point, for map rendering
  "map_url": "https://www.openstreetmap.org/directions?..."
}
```

---

## Key Trade-offs & Assumptions

| Decision | Reasoning |
|---|---|
| State-centroid coordinates | No geocoding API budget for 8k stations; jitter gives reasonable spread |
| Greedy fuel algorithm | Fast and predictable; DP would be more optimal but overkill at this scale |
| In-memory cache (LocMemCache) | Zero config; resets on restart; fine for dev/demo |
| Single endpoint, no DB | The task is stateless — a route plan doesn't need persistence |
| ORS free tier | 2000 requests/day; sufficient for demo/assessment |
| 10 MPG, 500-mile range | Standard long-haul truck assumptions |

---

## File Map

```
fuel-route-planner/
├── fuel_route/
│   ├── settings.py       Django config, ORS keys, cache, logging
│   └── urls.py           Mounts api/ at /api/v1/
├── api/
│   ├── apps.py           AppConfig — loads station index at startup
│   ├── urls.py           Single route: route-fuel/
│   ├── views.py          RouteFuelView — validates input, calls service, handles errors
│   ├── route_service.py  All business logic: geocode → route → optimise → cache
│   └── station_index.py  StationIndex class + KD-Tree spatial queries
└── fuel_prices.csv       Source data: 8k US truckstop diesel prices
```
