# orchestrator/watcher.py
import logging
import math
import statistics
import time
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor, as_completed

import boto3

from orchestrator.constants import MAX_PRICE_HISTORY

logger = logging.getLogger(__name__)


def usable_price(entry):
    """The entry's price when it is real evidence, else None.

    A poll error, a missing value, or a non-finite or non-positive price is
    not evidence; callers must not substitute a default.
    """
    if not isinstance(entry, dict) or entry.get("error"):
        return None
    price = entry.get("price")
    if isinstance(price, bool) or not isinstance(price, (int, float)):
        return None
    return float(price) if math.isfinite(price) and price > 0 else None


def pool_price(entry, instance_type, zone="", pick=max):
    """Price of one pool (region entry, instance type, availability zone).

    O8: prices differ per AZ. A known zone uses its own price; an unknown
    zone takes ``pick`` over the type's zones (max for a target that may
    launch in any of them, min for a source), so savings are not overstated.
    Entries without per-type data (older watchers) use the region headline.
    """
    if not isinstance(entry, dict) or entry.get("error"):
        return None
    types = entry.get("types")
    if not isinstance(types, dict):
        return usable_price(entry)
    zones = (types.get(instance_type) or {}).get("zones") or {}
    if zone:
        return usable_price({"price": zones.get(zone)})
    values = [p for p in (usable_price({"price": v}) for v in zones.values()) if p]
    return pick(values) if values else None


def target_pool_price(entry, instance_type, zone=""):
    """A target pool's price plus one standard deviation of its recent prices,
    so a gap that is only price noise does not justify a migration. An unknown
    zone takes the noisiest zone; older entries use the region's figure."""
    price = pool_price(entry, instance_type, zone)
    if price is None:
        return None
    types = entry.get("types") if isinstance(entry.get("types"), dict) else {}
    by_zone = (types.get(instance_type) or {}).get("zone_volatility") or {}
    volatility = by_zone.get(zone) if zone else max(by_zone.values(), default=None)
    if volatility is None:
        volatility = entry.get("volatility")
    ok = isinstance(volatility, (int, float)) and math.isfinite(volatility) and volatility > 0
    return price + (float(volatility) if ok else 0.0)


class SpotPriceWatcher:
    """
    Spot price watcher with optimizations:
    - Cached boto3 clients (no recreation overhead)
    - Parallel region polling (3x faster for 3 regions)
    """

    def __init__(self, regions, instance_type, max_workers=None, risk_provider=None):
        """
        Initialize spot price watcher.

        Args:
            regions: List of AWS regions to monitor
            instance_type: EC2 instance type to query prices for
            max_workers: Max parallel workers (default: number of regions)
        """
        self.regions = regions
        self.instance_type = instance_type
        # O6: extra instance types to price (the registered pools' types).
        self.types_provider = None
        self.risk_provider = risk_provider
        self.history = {r: [] for r in regions}
        self.pool_history = {}  # (region, instance type, zone) -> recent prices

        # Cache EC2 clients per region - avoids recreation overhead
        logger.info(f"Initializing EC2 clients for {len(regions)} regions")
        self.clients = {r: boto3.client("ec2", region_name=r) for r in regions}

        # Thread pool for parallel polling
        self.max_workers = max_workers or min(len(regions), 10)

    def _record_pool_price(self, key, price):
        """Append one price to a pool's history; its standard deviation so far."""
        history = self.pool_history.setdefault(key, [])
        history.append(price)
        del history[:-MAX_PRICE_HISTORY]
        return statistics.stdev(history) if len(history) > 1 else 0.0

    def poll(self):
        """
        Poll spot prices for all regions in parallel.

        Returns:
            Dict mapping region to price data
        """
        results = {}

        # Use ThreadPoolExecutor for parallel API calls
        with ThreadPoolExecutor(max_workers=self.max_workers) as executor:
            # Submit all region polls
            future_to_region = {
                executor.submit(self._poll_region, region): region
                for region in self.regions
            }

            # Collect results as they complete
            for future in as_completed(future_to_region):
                region = future_to_region[future]
                try:
                    results[region] = future.result()
                except Exception as e:
                    logger.error(f"Failed to poll {region}: {e}")
                    # Fail closed: no substitute price. A stale or sentinel
                    # value here once made the source look expensive (999.0)
                    # and could trigger an economic migration. Consumers skip
                    # entries whose price is None.
                    results[region] = {
                        "price": None,
                        "volatility": None,
                        "timestamp": time.time(),
                        "error": str(e),
                    }

        return results

    def _poll_region(self, region):
        """
        Poll spot price for a single region.

        Args:
            region: AWS region name

        Returns:
            Dict with price, volatility, and timestamp
        """
        ec2 = self.clients[region]  # Use cached client
        instance_types = {self.instance_type}
        if self.types_provider is not None:
            try:
                instance_types |= set(self.types_provider())
            except Exception as exc:
                logger.warning("Pool instance types unavailable: %s", exc)

        # StartTime=EndTime=now returns the current price of every
        # (instance type, AZ) pair in one call.
        now = datetime.now(timezone.utc)
        prices = ec2.describe_spot_price_history(
            InstanceTypes=sorted(instance_types),
            ProductDescriptions=["Linux/UNIX"],
            StartTime=now,
            EndTime=now,
        )["SpotPriceHistory"]

        types = {}
        for row in prices:
            itype = row.get("InstanceType", self.instance_type)
            zone = row.get("AvailabilityZone", "")
            zones = types.setdefault(itype, {"zones": {}})["zones"]
            zones.setdefault(zone, float(row["SpotPrice"]))  # newest row first
        for itype, data in types.items():
            data["zone_volatility"] = {
                zone: self._record_pool_price((region, itype, zone), price)
                for zone, price in data["zones"].items()
            }
        primary = (types.get(self.instance_type) or {}).get("zones")
        if not primary:
            raise RuntimeError(f"No price data available for {region}")
        if self.risk_provider:
            for itype, data in types.items():
                data.update(self.risk_provider(region, itype))

        latest = max(primary.values())

        self.history[region].append(latest)
        if len(self.history[region]) > MAX_PRICE_HISTORY:
            self.history[region].pop(0)

        # Calculate volatility
        volatility = (
            statistics.stdev(self.history[region])
            if len(self.history[region]) > 1
            else 0.0
        )

        risk = {
            k: v for k, v in types[self.instance_type].items()
            if k not in ("zones", "zone_volatility")
        }
        return {
            "price": latest,
            "volatility": volatility,
            "timestamp": time.time(),
            "types": types,
            **risk,
        }
