"""
Volatility Filter Engine

Penalizes buying in high volatility environments, using VIX.
"""
import json
import os
from typing import Dict

from context.market_context import MarketContext
from utils.data_fetcher import get_vix
import config


class VolatilityFilterEngine:
    """Analyzes volatility and applies a score penalty when VIX is high."""
    
    def run(self, context: MarketContext) -> None:
        """
        Execute volatility filter analysis.
        
        Args:
            context: Shared market context to write results to
        """
        # Fetch volatility data
        vix = get_vix()
        
        # VIX penalty
        penalty = 0.0
        if vix > config.VIX_HIGH_THRESHOLD:
            penalty += (vix - config.VIX_HIGH_THRESHOLD) * 0.01
        
        # Cap penalty at 0.4
        penalty = min(penalty, 0.4)
        
        # Build output
        output = {
            "vix": round(vix, 1),
            "penalty": round(penalty, 2),
        }
        
        # Write to context
        context.volatility = output
        
        # Write to JSON file
        self._write_report(output)
    
    def _write_report(self, output: Dict) -> None:
        """Write volatility report to JSON file."""
        report_path = os.path.join(config.REPORTS_DIR, "volatility.json")
        with open(report_path, "w") as f:
            json.dump(output, f, indent=2)
        print(f"✓ Volatility Filter report written to {report_path}")
