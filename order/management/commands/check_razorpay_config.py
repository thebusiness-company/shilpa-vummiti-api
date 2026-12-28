import os
from pathlib import Path

import requests
from django.core.management.base import BaseCommand
from dotenv import dotenv_values

from order.services.razorpay_config import (
    RazorpayConfigurationError,
    get_razorpay_credentials,
    get_razorpay_diagnostics,
    mask_razorpay_key_id,
)


class Command(BaseCommand):
    help = "Display safe, masked Razorpay runtime configuration diagnostics (never prints full credentials)."

    def add_arguments(self, parser):
        parser.add_argument(
            "--probe",
            action="store_true",
            help="Perform a safe read-only GET /v1/orders?count=1 check against Razorpay API (no order created).",
        )

    def handle(self, *args, **options):
        diag = get_razorpay_diagnostics()

        self.stdout.write("Razorpay Runtime Diagnostics (local/dev safe):")
        self.stdout.write(f"  Settings module         : {diag['settings_module']}")
        self.stdout.write(f"  DEBUG                   : {diag['debug']}")
        self.stdout.write(f"  .env file               : {diag['env_file_path']} (exists={diag['env_file_exists']})")
        self.stdout.write(f"  Frontend URL            : {diag['frontend_url']}")
        self.stdout.write(f"  Masked Key ID           : {diag['masked_key_id']}")
        self.stdout.write(f"  Key mode                : {diag['mode']}")
        self.stdout.write(f"  Key ID configured       : {diag['key_id_configured']}")
        self.stdout.write(f"  Key Secret configured   : {diag['key_secret_configured']}")
        self.stdout.write(f"  Webhook Secret set      : {diag['webhook_secret_configured']}")
        if diag["expected_mode"]:
            self.stdout.write(f"  Expected mode           : {diag['expected_mode']}")

        if diag["debug"] and diag["mode"] == "live":
            self.stdout.write(
                self.style.WARNING(
                    "  WARNING: Live Razorpay key detected while DEBUG=True. Use rzp_test_ keys for local development."
                )
            )

        env_path = Path(diag["env_file_path"])
        if env_path.exists():
            file_vals = dotenv_values(env_path)
            for var_name in ("RAZORPAY_KEY_ID", "RAZORPAY_KEY_SECRET", "RAZORPAY_WEBHOOK_SECRET"):
                file_val = (file_vals.get(var_name) or "").strip()
                os_val = (os.environ.get(var_name) or "").strip()
                if file_val and os_val and file_val != os_val:
                    label = mask_razorpay_key_id(file_val) if var_name == "RAZORPAY_KEY_ID" else "<SET>"
                    os_label = mask_razorpay_key_id(os_val) if var_name == "RAZORPAY_KEY_ID" else "<SET>"
                    self.stdout.write(
                        self.style.WARNING(
                            f"  WARNING: OS env overrides .env for {var_name} (.env={label}, os.environ={os_label}). Restart shell/server."
                        )
                    )
                elif not file_val and os_val:
                    os_label = mask_razorpay_key_id(os_val) if var_name == "RAZORPAY_KEY_ID" else "<SET>"
                    self.stdout.write(
                        self.style.WARNING(
                            f"  WARNING: {var_name} is missing/commented in .env but still set in os.environ ({os_label})."
                        )
                    )

        try:
            key_id, key_secret = get_razorpay_credentials()
            self.stdout.write(self.style.SUCCESS("  Validation              : OK"))
        except RazorpayConfigurationError as exc:
            self.stdout.write(self.style.ERROR(f"  Validation              : FAILED - {exc}"))
            return

        if options.get("probe"):
            try:
                resp = requests.get(
                    "https://api.razorpay.com/v1/orders",
                    params={"count": 1},
                    auth=(key_id, key_secret),
                    timeout=10,
                )
            except requests.RequestException as exc:
                self.stdout.write(self.style.ERROR(f"  API probe               : NETWORK ERROR ({exc.__class__.__name__})"))
                return

            if 200 <= resp.status_code < 300:
                self.stdout.write(self.style.SUCCESS(f"  API probe (read-only)   : OK (HTTP {resp.status_code})"))
            else:
                try:
                    err = resp.json().get("error", {})
                except ValueError:
                    err = {}
                self.stdout.write(
                    self.style.ERROR(
                        f"  API probe (read-only)   : FAILED (HTTP {resp.status_code}, "
                        f"code={err.get('code')}, description={err.get('description')})"
                    )
                )

