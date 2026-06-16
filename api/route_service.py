"""
Route + fuel optimization service.

Single responsibility: given (origin, destination) strings,
  1. Geocode both via ORS  (1 call)
  2. Get driving route      (1 call)
  3. Walk polyline and pick cheapest fuel stops
  4. Return structured result

Total external API calls: 2  (well within the 1-3 target).
"""

import math
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from typing import List, Dict, Any

import requests
from django.conf import settings
from django.core.cache import cache

from .station_index import station_index, _haversine_miles

logger = logging.getLogger(__name__)

VEHICLE_RANGE_MILES = 500          # max range on full tank
FUEL_EFFICIENCY_MPG = 10           # miles per gallon
REFUEL_TRIGGER_MILES = 400         # start looking for fuel at 400 mi remaining
CORRIDOR_RADIUS_MILES = 50         # search radius around route waypoints
ORS_TIMEOUT = 30                   # seconds

# ------------------------------------------------------------------
# ORS helpers
# ------------------------------------------------------------------

def _ors_headers():
    return {
        "Authorization": settings.ORS_API_KEY,
        "Content-Type": "application/json",
    }


def _geocode(place: str) -> Dict[str, float]:
    """Return {'lat': ..., 'lng': ..., 'label': ...} for a US place string."""
    url = f"{settings.ORS_GEOCODE_BASE_URL}/geocode/search"
    params = {
        "api_key": settings.ORS_API_KEY,
        "text": place,
        "boundary.country": "US",
        "size": 1,
    }
    resp = requests.get(url, params=params, timeout=ORS_TIMEOUT)
    resp.raise_for_status()
    data = resp.json()
    features = data.get("features", [])
    if not features:
        raise ValueError(f"Could not geocode location: '{place}'")
    coords = features[0]["geometry"]["coordinates"]  # [lng, lat]
    label = features[0]["properties"].get("label", place)
    return {"lat": coords[1], "lng": coords[0], "label": label}


def _get_route(origin: Dict, dest: Dict) -> Dict[str, Any]:
    """
    Call ORS directions API once.
    Returns: {
        'distance_miles': float,
        'duration_seconds': float,
        'polyline_points': [(lat, lng), ...]   decoded
    }
    """
    url = f"{settings.ORS_BASE_URL}/directions/driving-car/geojson"
    body = {
        "coordinates": [
            [origin["lng"], origin["lat"]],
            [dest["lng"], dest["lat"]],
        ],
        "instructions": False,
        "geometry_simplify": True,
    }
    resp = requests.post(
        url,
        json=body,
        headers=_ors_headers(),
        params={"api_key": settings.ORS_API_KEY},
        timeout=ORS_TIMEOUT,
    )
    if not resp.ok:
        logger.error("ORS directions error %s: %s", resp.status_code, resp.text[:500])
    resp.raise_for_status()
    data = resp.json()

    feature = data["features"][0]
    props = feature["properties"]["summary"]
    distance_m = props["distance"]
    duration_s = props["duration"]

    # GeoJSON geometry is [[lng, lat], ...] — convert to (lat, lng) tuples
    coords_raw = feature["geometry"]["coordinates"]
    points = [(c[1], c[0]) for c in coords_raw]

    return {
        "distance_miles": distance_m * 0.000621371,
        "duration_seconds": duration_s,
        "polyline_points": points,
    }


# ------------------------------------------------------------------
# Fuel optimization
# ------------------------------------------------------------------

def _downsample(points: List[tuple], min_interval_miles: float = 5.0) -> List[tuple]:
    """Return a thinned copy of points, keeping one per min_interval_miles."""
    if not points:
        return points
    result = [points[0]]
    accumulated = 0.0
    for i in range(1, len(points)):
        accumulated += _haversine_miles(
            points[i-1][0], points[i-1][1], points[i][0], points[i][1]
        )
        if accumulated >= min_interval_miles:
            result.append(points[i])
            accumulated = 0.0
    if result[-1] != points[-1]:
        result.append(points[-1])
    return result


def _cumulative_distances(points: List[tuple]) -> List[float]:
    """Return list of cumulative miles from start for each point."""
    dists = [0.0]
    for i in range(1, len(points)):
        d = _haversine_miles(
            points[i-1][0], points[i-1][1],
            points[i][0],   points[i][1],
        )
        dists.append(dists[-1] + d)
    return dists


def _find_fuel_stops(points: List[tuple], total_miles: float) -> List[Dict]:
    """
    Greedy algorithm:
      - Start with full tank (500 mi range).
      - Every time remaining range drops below REFUEL_TRIGGER_MILES,
        scan a corridor window ahead for the cheapest station.
      - Pick the cheapest one reachable before the tank runs out.
    Returns list of stop dicts ordered by route position.
    """
    cum = _cumulative_distances(points)
    stops = []
    miles_since_refuel = 0.0
    last_stop_dist = 0.0

    i = 1
    while i < len(points):
        segment = cum[i] - cum[i-1]
        miles_since_refuel += segment

        remaining_range = VEHICLE_RANGE_MILES - miles_since_refuel

        if remaining_range <= REFUEL_TRIGGER_MILES or remaining_range < 50:
            # Look ahead up to the point we'd run out
            max_lookahead_dist = cum[i] + remaining_range - 10  # 10mi safety buffer

            # Collect candidate waypoints in the lookahead window.
            # Skip points closer than 5 miles to the previous searched point —
            # the 50-mile station radius makes finer resolution pointless.
            candidates = []
            last_searched_dist = -999.0
            for j in range(i, len(points)):
                if cum[j] > max_lookahead_dist:
                    break
                if cum[j] - last_searched_dist < 5.0:
                    continue
                last_searched_dist = cum[j]
                lat, lng = points[j]
                station = station_index.cheapest_near_point(
                    lat, lng, CORRIDOR_RADIUS_MILES
                )
                if station is not None:
                    candidates.append((cum[j], station))

            if not candidates:
                # No stations found — push to next waypoint
                i += 1
                continue

            # Pick cheapest among candidates
            best_dist, best_station = min(candidates, key=lambda x: x[1]['Retail Price'])

            # Avoid duplicate stops too close together (< 80 miles)
            if stops and (best_dist - last_stop_dist) < 80:
                i += 1
                continue

            gallons_here = miles_since_refuel / FUEL_EFFICIENCY_MPG
            stop = {
                "name": str(best_station["Truckstop Name"]).strip(),
                "address": str(best_station["Address"]).strip(),
                "city": str(best_station["City"]).strip(),
                "state": str(best_station["State"]).strip(),
                "price_per_gallon": round(float(best_station["Retail Price"]), 3),
                "gallons_purchased": round(gallons_here, 2),
                "cost_at_stop": round(gallons_here * float(best_station["Retail Price"]), 2),
                "distance_from_start_miles": round(best_dist, 1),
                "lat": round(float(best_station["lat"]), 6),
                "lng": round(float(best_station["lng"]), 6),
            }
            stops.append(stop)
            miles_since_refuel = 0.0
            last_stop_dist = best_dist

        i += 1

    return stops


# ------------------------------------------------------------------
# Public entry point
# ------------------------------------------------------------------

def plan_route(origin: str, destination: str) -> Dict[str, Any]:
    """
    Main service function.  Returns full route + fuel plan.
    Results are cached in Django's local-memory cache.
    """
    cache_key = f"route:{origin.lower().strip()}:{destination.lower().strip()}"
    cached = cache.get(cache_key)
    if cached:
        logger.info("Cache hit for route %s → %s", origin, destination)
        return cached

    # Step 1 — geocode both locations in parallel
    logger.info("Geocoding: %s | %s", origin, destination)
    t0 = time.monotonic()
    with ThreadPoolExecutor(max_workers=2) as pool:
        origin_future = pool.submit(_geocode, origin)
        dest_future = pool.submit(_geocode, destination)
        origin_geo = origin_future.result(timeout=ORS_TIMEOUT)
        dest_geo = dest_future.result(timeout=ORS_TIMEOUT)
    logger.info("Geocoding done in %.2fs", time.monotonic() - t0)

    # Step 2 — routing (1 POST)
    logger.info("Fetching route from ORS")
    t0 = time.monotonic()
    route = _get_route(origin_geo, dest_geo)
    logger.info("Routing done in %.2fs", time.monotonic() - t0)

    total_miles = route["distance_miles"]
    points = route["polyline_points"]

    # Step 3 — fuel optimisation (pure in-memory)
    # Downsample to one point per 5 miles — the 50-mile station radius
    # makes finer resolution pointless, and ORS geojson routes can have
    # 10k+ points even with geometry_simplify enabled.
    search_points = _downsample(points, min_interval_miles=5.0)
    logger.info("Fuel optimisation over %d points (downsampled from %d)", len(search_points), len(points))
    t0 = time.monotonic()
    fuel_stops = _find_fuel_stops(search_points, total_miles)
    logger.info("Fuel optimisation done in %.2fs — %d stops", time.monotonic() - t0, len(fuel_stops))

    # Final leg fuel cost (miles since last stop → destination)
    last_stop_dist = fuel_stops[-1]["distance_from_start_miles"] if fuel_stops else 0
    remaining_miles = total_miles - last_stop_dist
    remaining_gallons = remaining_miles / FUEL_EFFICIENCY_MPG

    # Total cost
    total_gallons = sum(s["gallons_purchased"] for s in fuel_stops) + remaining_gallons
    total_cost = sum(s["cost_at_stop"] for s in fuel_stops)
    # Add cost for final remaining fuel at last stop price (or average)
    if fuel_stops:
        last_price = fuel_stops[-1]["price_per_gallon"]
    else:
        last_price = sum(s["price_per_gallon"] for s in fuel_stops) / max(len(fuel_stops), 1) if fuel_stops else 3.20
    total_cost += remaining_gallons * last_price

    result = {
        "origin": {"label": origin_geo["label"], "lat": origin_geo["lat"], "lng": origin_geo["lng"]},
        "destination": {"label": dest_geo["label"], "lat": dest_geo["lat"], "lng": dest_geo["lng"]},
        "route_summary": {
            "total_distance_miles": round(total_miles, 1),
            "estimated_duration_hours": round(route["duration_seconds"] / 3600, 2),
            "total_fuel_cost_usd": round(total_cost, 2),
            "total_gallons_used": round(total_gallons, 2),
            "number_of_fuel_stops": len(fuel_stops),
        },
        "fuel_stops": fuel_stops,
        "route_polyline": points[::10],   # thin to every 10th point for map rendering
        "map_url": (
            f"https://www.openstreetmap.org/directions?"
            f"engine=osrm_car&route="
            f"{origin_geo['lat']}%2C{origin_geo['lng']}%3B"
            f"{dest_geo['lat']}%2C{dest_geo['lng']}"
        ),
    }

    cache.set(cache_key, result)
    return result
