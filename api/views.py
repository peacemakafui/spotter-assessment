import logging
from concurrent.futures import TimeoutError as FuturesTimeoutError
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework import status
import requests

from .route_service import plan_route

logger = logging.getLogger(__name__)


class RouteFuelView(APIView):
    """
    POST /api/v1/route-fuel/

    Body:
        {
            "origin": "New York, NY",
            "destination": "Los Angeles, CA"
        }

    Returns optimal fuel stops + total cost for the route.
    """

    def post(self, request):
        origin = request.data.get("origin", "").strip()
        destination = request.data.get("destination", "").strip()

        if not origin or not destination:
            return Response(
                {"error": "Both 'origin' and 'destination' are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            result = plan_route(origin, destination)
            return Response(result, status=status.HTTP_200_OK)

        except ValueError as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)

        except requests.exceptions.HTTPError as e:
            logger.error("ORS API error: %s", e)
            if e.response is not None and e.response.status_code == 401:
                return Response(
                    {"error": "Routing API key invalid or missing. Set ORS_API_KEY env var."},
                    status=status.HTTP_503_SERVICE_UNAVAILABLE,
                )
            return Response(
                {"error": f"Routing service error: {e}"},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        except (requests.exceptions.Timeout, FuturesTimeoutError):
            return Response(
                {"error": "Routing service timed out. Try again in a moment."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        except requests.exceptions.ConnectionError:
            return Response(
                {"error": "Could not reach routing service. Check network."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        except Exception as e:
            logger.exception("Unexpected error in RouteFuelView")
            return Response(
                {"error": f"Internal server error: {str(e)}"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

    def get(self, request):
        """Health check / usage info."""
        return Response({
            "service": "Fuel Route Planner API",
            "version": "1.0.0",
            "usage": {
                "method": "POST",
                "endpoint": "/api/v1/route-fuel/",
                "body": {
                    "origin": "string  (e.g. 'Chicago, IL')",
                    "destination": "string  (e.g. 'Dallas, TX')",
                },
            },
            "assumptions": {
                "vehicle_range_miles": 500,
                "fuel_efficiency_mpg": 10,
                "fuel_database": "8000+ US truckstop stations",
                "optimization": "cheapest price within 50-mile route corridor",
            },
        })
