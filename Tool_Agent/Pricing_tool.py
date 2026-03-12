# Copyright (c) Microsoft. All rights reserved.

import asyncio
import os
from typing import Annotated

import requests
from agent_framework import tool
from agent_framework.azure import AzureOpenAIResponsesClient
from azure.identity import AzureCliCredential
from dotenv import load_dotenv
from pydantic import Field
from urllib.parse import quote

# Load environment variables from .env file
load_dotenv()

# <define_tool>
@tool(approval_mode="never_require")
def get_vm_price(
    sku: Annotated[str, Field(description="Azure VM ARM SKU name, e.g., 'Standard_D4s_v3'")],
    region: Annotated[str, Field(description="Azure ARM region name, e.g., 'westeurope', 'canadacentral'")],
    hours_per_month: Annotated[int, Field(description="Hours per month to estimate cost. Default 730")] = 730,
) -> str:
    """
    Look up the pay-as-you-go retail price for an Azure VM SKU in a region
    using the public Azure Retail Prices API, and return an estimated monthly
    cost using `hours_per_month` (default 730).
    """
    base_url = "https://prices.azure.com/api/retail/prices"
    # OData filter: serviceName eq 'Virtual Machines' AND armSkuName eq '...' AND armRegionName eq '...'
    # Note: armRegionName uses ARM canonical names (e.g., 'westeurope', 'canadacentral').
    odata_filter = (
        f"serviceName eq 'Virtual Machines' and armSkuName eq '{sku}' and armRegionName eq '{region}'"
    )
    try:
        # Properly encode the filter (ensure '&' not '&amp;')
        url = f"{base_url}?$filter={quote(odata_filter)}&$top=1"
        resp = requests.get(url, timeout=10)
        resp.raise_for_status()
        data = resp.json()
        items = data.get("Items", [])
        if not items:
            return (
                f"No retail price found for SKU '{sku}' in region '{region}'. "
                f"Check the SKU/region names (e.g., 'Standard_D4s_v3', 'westeurope')."
            )

        it = items[0]
        price = it.get("unitPrice")
        currency = it.get("currencyCode", "USD")
        uom = it.get("unitOfMeasure", "1 Hour")  # typically '1 Hour' for VMs
        meter_name = it.get("meterName") or it.get("skuName") or it.get("productName")

        if price is None:
            return (
                f"Found a matching item for {sku} in {region}, but unitPrice is missing. "
                f"Try another SKU or verify availability."
            )

        # Monthly estimate
        monthly = float(price) * float(hours_per_month)

        # Nice formatting (e.g., 2 decimals)
        hourly_str = f"{price:,.4f}".rstrip('0').rstrip('.')  # keep precision on small hourly prices
        monthly_str = f"{monthly:,.2f}"

        return (
            f"{sku} in {region}\n"
            f"- Hourly: {hourly_str} {currency} per {uom}"
            f"{f' (meter: {meter_name})' if meter_name else ''}\n"
            f"- Monthly (~{hours_per_month} hrs): {monthly_str} {currency}"
        )
    except requests.HTTPError as e:
        return f"Pricing API HTTP error: {e.response.status_code} {e.response.text[:200]}"
    except Exception as e:
        return f"Pricing API error: {e}"
# </define_tool>

async def main() -> None:
    credential = AzureCliCredential()
    client = AzureOpenAIResponsesClient(
        project_endpoint=os.environ["AZURE_AI_PROJECT_ENDPOINT"],
        deployment_name=os.environ["AZURE_OPENAI_RESPONSES_DEPLOYMENT_NAME"],
        credential=credential,
    )

    # <create_agent_with_tools>
    agent = client.as_agent(
        name="AzureVmPricingAgent",
        instructions=(
            "You are an Azure VM pricing assistant."
            "When asked about a SKU price in a region, call get_vm_price(sku, region). "
            "If the user gives a display region (like 'West Europe'), convert it to the ARM name "
            "('westeurope') when possible."
        ),
        tools=get_vm_price,
    )
    # </create_agent_with_tools>

    # <run_agent>
    # Example prompt the model can turn into a tool call:
    result = await agent.run("What's the pay-as-you-go price for Standard_D4s_v3 in westeurope?")
    print(f"Agent: {result}")
    # </run_agent>


if __name__ == "__main__":
    asyncio.run(main())
