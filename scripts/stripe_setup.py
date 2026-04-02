#!/usr/bin/env python3
"""Create Valt products and prices in Stripe.

Usage:
    STRIPE_SECRET_KEY=sk_test_... python scripts/stripe_setup.py

This creates the Pro plan product and monthly price in your Stripe account.
Copy the output price ID into your .env as STRIPE_PRO_PRICE_ID.
"""

from __future__ import annotations

import os
import sys

import stripe


def main() -> None:
    api_key = os.environ.get("STRIPE_SECRET_KEY")
    if not api_key:
        print("Error: STRIPE_SECRET_KEY environment variable is required")
        sys.exit(1)

    stripe.api_key = api_key

    print("Creating Valt Pro product...")
    product = stripe.Product.create(
        name="Valt Pro",
        description="Valt Pro plan - 500K entries, 5 GB storage, 10 producers",
        metadata={"valt_plan": "pro"},
    )
    print(f"  Product: {product.id}")

    print("Creating monthly price ($9/mo)...")
    price = stripe.Price.create(
        product=product.id,
        unit_amount=900,  # $9.00
        currency="usd",
        recurring={"interval": "month"},
    )
    print(f"  Price: {price.id}")

    print()
    print("Add this to your .env file:")
    print(f"  STRIPE_PRO_PRICE_ID={price.id}")


if __name__ == "__main__":
    main()
