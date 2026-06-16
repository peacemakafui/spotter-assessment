# Fuel Route Planner API

A Django REST API that plans the most cost-effective fuel stops for a road trip across the USA.

## Features

- Accepts any two US city/state strings as origin and destination
- Calls OpenRouteService (free) **once** for routing — geocoding counts as part of the same interaction
- Loads 8,000+ fuel station prices into an in-memory KD-Tree at startup — zero DB queries per request
- Greedy corridor-scan algorithm picks the cheapest station within 50 miles of the route every ~400 miles
- Returns total fuel cost, per-stop breakdown, and a thinned polyline for map rendering
- Results are cached in-process — identical routes respond in milliseconds on repeat

---

## Quick Start

### 1. Clone & install

```bash
git clone <repo>
cd fuel-route-planner
pip install -r requirements.txt
```

### 2. Get a free ORS API key

Sign up at https://openrouteservice.org/ → Dashboard → Copy your API key.
The free tier gives **2,000 requests/day** — more than enough.

```bash
export ORS_API_KEY=your_key_here
```

### 3. Run

```bash
python manage.py runserver
```

The station index loads at startup (takes ~1 second). You'll see:

```
Loaded 6738 fuel stations into KD-Tree
```

---

## API Reference

### `GET /api/v1/route-fuel/`

Health check + usage info. No auth required.

### `POST /api/v1/route-fuel/`

**Request body (JSON):**
```json
{
    "origin": "New York, NY",
    "destination": "Los Angeles, CA"
}
```

**Response:**
```json
{
    "origin": {
        "label": "New York, New York, United States",
        "lat": 40.71427,
        "lng": -74.00597
    },
    "destination": {
        "label": "Los Angeles, California, United States",
        "lat": 34.05223,
        "lng": -118.24368
    },
    "route_summary": {
        "total_distance_miles": 2789.4,
        "estimated_duration_hours": 38.5,
        "total_fuel_cost_usd": 891.22,
        "total_gallons_used": 278.9,
        "number_of_fuel_stops": 7
    },
    "fuel_stops": [
        {
            "name": "SHEETZ #345",
            "address": "I-78, EXIT 13",
            "city": "Bethel",
            "state": "PA",
            "price_per_gallon": 2.899,
            "gallons_purchased": 40.0,
            "cost_at_stop": 115.96,
            "distance_from_start_miles": 98.3,
            "lat": 40.459,
            "lng": -75.981
        }
        // ... more stops
    ],
    "route_polyline": [[40.714, -74.005], [40.612, -75.123], ...],
    "map_url": "https://www.openstreetmap.org/directions?..."
}
```

---

## System Design

```
POST /api/v1/route-fuel/
         │
         ▼
  Input validation
         │
         ▼
  Django cache check ──► cache hit → return immediately
         │
         ▼ cache miss
  ORS Geocode (2× GET)   ←── Origin + Destination → lat/lng
         │
         ▼
  ORS Directions (1× POST) ←── Returns GeoJSON polyline + distance
         │
         ▼
  In-memory KD-Tree scan   ←── No I/O. Loaded once at startup.
  Greedy corridor algorithm
         │
         ▼
  Build response + cache
         │
         ▼
  Return JSON
```

### External API calls per request: 2–3
- 2× geocode GET (origin, destination) — these are lightweight, sub-100ms each
- 1× directions POST — returns the full polyline

### Algorithm

1. Decode route polyline into ordered lat/lng waypoints
2. Walk waypoints accumulating miles driven since last refuel
3. When remaining range drops below 400 miles, scan a 50-mile corridor ahead
4. Among all stations reachable before the tank runs dry, pick the one with the **lowest price/gallon**
5. Reset miles counter. Repeat to destination.
6. Total cost = Σ(gallons_purchased × price) for each stop

### Why KD-Tree?

With 6,700+ stations, a naive O(N) scan per waypoint would be slow.
A KD-Tree gives O(log N) spatial queries. At 80 waypoints per route, this is the difference between ~5ms and ~540ms for the optimization step.

---

## Testing with Postman

1. `POST http://localhost:8000/api/v1/route-fuel/`
2. Headers: `Content-Type: application/json`
3. Body (raw JSON):
```json
{
    "origin": "Chicago, IL",
    "destination": "Houston, TX"
}
```

**Example routes to demo:**
- `Chicago, IL` → `Houston, TX`  (~1,100 miles, ~2-3 stops)
- `New York, NY` → `Los Angeles, CA`  (~2,800 miles, ~6-7 stops)
- `Seattle, WA` → `Miami, FL`  (~3,300 miles, ~8 stops)

---

## Project Structure

```
fuel-route-planner/
├── manage.py
├── requirements.txt
├── fuel_prices.csv          # 8,000+ US truckstop prices
├── fuel_route/
│   ├── settings.py
│   └── urls.py
└── api/
    ├── apps.py              # Loads KD-Tree at startup
    ├── station_index.py     # Spatial index + cheapest-station query
    ├── route_service.py     # ORS calls + greedy fuel optimizer
    ├── views.py             # DRF API view
    └── urls.py
```

---

## Environment Variables

| Variable | Required | Description |
|---|---|---|
| `ORS_API_KEY` | Yes | OpenRouteService API key (free at openrouteservice.org) |

---

## Assumptions

- Vehicle starts with a full tank (500 miles range)
- Vehicle achieves exactly 10 MPG
- Fuel prices are as-provided in the CSV (no live price updates)
- Station coordinates are derived from state centroids + deterministic spread (CSV has no lat/lng)
- "Optimal" = lowest price per gallon within a 50-mile corridor of the route
