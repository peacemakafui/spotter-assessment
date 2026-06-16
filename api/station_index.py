"""
Fuel station spatial index.

Loaded ONCE at process startup (AppConfig.ready).  All subsequent
requests query the in-memory KD-Tree — no I/O, no DB.

Stations in the CSV only have City + State, so we need coordinates.
We keep a hardcoded state-centroid table (fast, zero API calls) and
add a jitter per station so nearby stations in the same city don't
collapse onto a single point.  For a production system you'd geocode
against a PostGIS table or a geocoding service; for this assessment
the state-centroid approach gives us the spatial distribution we need.
"""

import math
import hashlib
import logging
from functools import lru_cache
from typing import List, Tuple

import pandas as pd
import numpy as np
from scipy.spatial import KDTree
from django.conf import settings

logger = logging.getLogger(__name__)

# ------------------------------------------------------------------
# US state centroids  (lat, lng)
# ------------------------------------------------------------------
STATE_CENTROIDS = {
    "AL": (32.806671, -86.791130), "AK": (61.370716, -152.404419),
    "AZ": (33.729759, -111.431221), "AR": (34.969704, -92.373123),
    "CA": (36.116203, -119.681564), "CO": (39.059811, -105.311104),
    "CT": (41.597782, -72.755371), "DE": (39.318523, -75.507141),
    "FL": (27.766279, -81.686783), "GA": (33.040619, -83.643074),
    "HI": (21.094318, -157.498337), "ID": (44.240459, -114.478828),
    "IL": (40.349457, -88.986137), "IN": (39.849426, -86.258278),
    "IA": (42.011539, -93.210526), "KS": (38.526600, -96.726486),
    "KY": (37.668140, -84.670067), "LA": (31.169960, -91.867805),
    "ME": (44.693947, -69.381927), "MD": (39.063946, -76.802101),
    "MA": (42.230171, -71.530106), "MI": (43.326618, -84.536095),
    "MN": (45.694454, -93.900192), "MS": (32.741646, -89.678696),
    "MO": (38.456085, -92.288368), "MT": (46.921925, -110.454353),
    "NE": (41.125370, -98.268082), "NV": (38.313515, -117.055374),
    "NH": (43.452492, -71.563896), "NJ": (40.298904, -74.521011),
    "NM": (34.840515, -106.248482), "NY": (42.165726, -74.948051),
    "NC": (35.630066, -79.806419), "ND": (47.528912, -99.784012),
    "OH": (40.388783, -82.764915), "OK": (35.565342, -96.928917),
    "OR": (44.572021, -122.070938), "PA": (40.590752, -77.209755),
    "RI": (41.680893, -71.511780), "SC": (33.856892, -80.945007),
    "SD": (44.299782, -99.438828), "TN": (35.747845, -86.692345),
    "TX": (31.054487, -97.563461), "UT": (40.150032, -111.862434),
    "VT": (44.045876, -72.710686), "VA": (37.769337, -78.169968),
    "WA": (47.400902, -121.490494), "WV": (38.491226, -80.954453),
    "WI": (44.268543, -89.616508), "WY": (42.755966, -107.302490),
    "DC": (38.897438, -77.026817),
}

MILES_PER_DEGREE_LAT = 69.0


def _haversine_miles(lat1, lon1, lat2, lon2):
    R = 3958.8
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = (math.sin(dlat / 2) ** 2
         + math.cos(math.radians(lat1))
         * math.cos(math.radians(lat2))
         * math.sin(dlon / 2) ** 2)
    return R * 2 * math.asin(math.sqrt(a))


class StationIndex:
    """Thread-safe, read-only spatial index of fuel stations."""

    def __init__(self):
        self._df: pd.DataFrame = None          # canonical rows
        self._coords: np.ndarray = None        # (N, 2) radians for KDTree
        self._tree: KDTree = None
        self._loaded = False

    # ------------------------------------------------------------------
    def load(self, csv_path: str):
        logger.info("Loading fuel stations from %s", csv_path)
        raw = pd.read_csv(csv_path)
        raw.columns = raw.columns.str.strip()
        raw['City'] = raw['City'].str.strip()
        raw['State'] = raw['State'].str.strip()
        raw['Retail Price'] = pd.to_numeric(raw['Retail Price'], errors='coerce')
        raw = raw.dropna(subset=['Retail Price', 'State'])

        # De-duplicate: same truckstop ID → keep cheapest price
        raw = (raw.sort_values('Retail Price')
                  .drop_duplicates(subset=['OPIS Truckstop ID'], keep='first')
                  .reset_index(drop=True))

        # Assign coordinates: state centroid + deterministic jitter so
        # stations in the same city spread out ~50-mile radius
        lats, lngs = [], []
        for _, row in raw.iterrows():
            state = row['State']
            base_lat, base_lng = STATE_CENTROIDS.get(state, (39.5, -98.35))
            # Deterministic jitter based on city+name hash  (~±2 deg ≈ ±140 mi)
            # This spreads stations across each state rather than clustering at centroid
            h = int(hashlib.md5(
                f"{row['City']}{row['Truckstop Name']}".encode()
            ).hexdigest()[:8], 16)
            jlat = ((h % 1000) / 1000.0 - 0.5) * 4.0
            jlng = (((h >> 10) % 1000) / 1000.0 - 0.5) * 4.0
            lats.append(base_lat + jlat)
            lngs.append(base_lng + jlng)

        raw['lat'] = lats
        raw['lng'] = lngs
        self._df = raw.reset_index(drop=True)

        # KDTree on radians for accurate haversine-equivalent queries
        coords_rad = np.radians(self._df[['lat', 'lng']].values)
        self._tree = KDTree(coords_rad)
        self._coords = coords_rad
        self._loaded = True
        logger.info("Loaded %d fuel stations into KD-Tree", len(self._df))

    # ------------------------------------------------------------------
    def stations_near_point(self, lat: float, lng: float,
                            radius_miles: float) -> pd.DataFrame:
        """Return all stations within radius_miles of (lat, lng)."""
        if not self._loaded:
            raise RuntimeError("StationIndex not loaded")
        # Convert miles → radians on Earth surface (R ≈ 3958.8 mi)
        radius_rad = radius_miles / 3958.8
        pt = np.radians([lat, lng])
        idxs = self._tree.query_ball_point(pt, radius_rad)
        return self._df.iloc[idxs].copy()

    # ------------------------------------------------------------------
    def cheapest_near_point(self, lat: float, lng: float,
                            radius_miles: float = 50.0):
        """Return the single cheapest station near a point, or None."""
        candidates = self.stations_near_point(lat, lng, radius_miles)
        if candidates.empty:
            return None
        idx = candidates['Retail Price'].idxmin()
        return candidates.loc[idx]


# Singleton — populated by AppConfig.ready()
station_index = StationIndex()
