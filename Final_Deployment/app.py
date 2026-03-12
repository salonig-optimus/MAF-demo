# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "microsoft-agents-hosting-aiohttp",
#   "microsoft-agents-hosting-core",
#   "microsoft-agents-authentication-msal",
#   "microsoft-agents-activity",
#   "agent-framework",          # <— meta package exposes agent_framework + azure/openai clients
#   "aiohttp",
#   "azure-identity",
#   "python-dotenv",
#   "requests"
# ]
# ///
# Copyright (c) Microsoft. All rights reserved.

import os
from dataclasses import dataclass
from typing import Annotated
from urllib.parse import quote
import requests

from dotenv import load_dotenv
load_dotenv()

from pydantic import Field

from agent_framework import Agent, tool
from agent_framework.azure import AzureOpenAIResponsesClient  # Foundry/Azure client
from azure.identity import DefaultAzureCredential
from azure.identity import ManagedIdentityCredential

from aiohttp import web
from aiohttp.web_middlewares import middleware

from microsoft_agents.activity import load_configuration_from_env
from microsoft_agents.authentication.msal import MsalConnectionManager
from microsoft_agents.hosting.aiohttp import CloudAdapter, start_agent_process
from microsoft_agents.hosting.core import (
    AgentApplication,
    AuthenticationConstants,
    Authorization,
    ClaimsIdentity,
    MemoryStorage,
    TurnContext,
    TurnState,
)

# ----------------------------------------------------------------------
# Tool: Azure Retail Prices (pay-as-you-go VM price lookup)
# ----------------------------------------------------------------------
@tool(approval_mode="never_require")
def get_vm_price(
    sku: Annotated[str, Field(description="Azure VM ARM SKU name, e.g., 'Standard_D4s_v3'")],
    region: Annotated[str, Field(description="Azure ARM region name, e.g., 'westeurope', 'canadacentral'")],
) -> str:
    """
    Look up the pay-as-you-go retail price for an Azure VM SKU in a region
    using the public Azure Retail Prices API.
    Returns a short text with the first matching item.
    """
    base_url = "https://prices.azure.com/api/retail/prices"
    # OData filter: serviceName eq 'Virtual Machines' AND armSkuName eq '...' AND armRegionName eq '...'
    odata_filter = (
        f"serviceName eq 'Virtual Machines' and armSkuName eq '{sku}' and armRegionName eq '{region}'"
    )
    try:
        url = f"{base_url}?$filter={quote(odata_filter)}&$top=1"  # NOTE: use '&' not '&amp;'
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
        uom = it.get("unitOfMeasure", "1 Hour")
        meter_name = it.get("meterName") or it.get("skuName") or it.get("productName")
        return f"{sku} in {region}: {price} {currency} per {uom}" + (f" (meter: {meter_name})" if meter_name else "")
    except requests.HTTPError as e:
        return f"Pricing API HTTP error: {e.response.status_code} {e.response.text[:200]}"
    except Exception as e:
        return f"Pricing API error: {e}"

# ----------------------------------------------------------------------
# App configuration + MSAL hosting wiring
# ----------------------------------------------------------------------
@dataclass
class AppConfig:
    use_anonymous_mode: bool
    port: int
    agents_sdk_config: dict

def load_app_config() -> AppConfig:
    agents_sdk_config = load_configuration_from_env(os.environ)
    use_anonymous_mode = os.environ.get("USE_ANONYMOUS_MODE", "true").lower() == "true"
    port = int(os.getenv("PORT", "3978"))
    return AppConfig(use_anonymous_mode=use_anonymous_mode, port=port, agents_sdk_config=agents_sdk_config)


def build_connection_manager(config: AppConfig) -> MsalConnectionManager | None:
    """
    UAMI bot identity.
    With USE_ANONYMOUS_MODE=false, authenticate using the User-Assigned Managed Identity
    whose Client ID is in MicrosoftAppId (or the CONNECTIONS__...__CLIENTID alias).

    This helper ships with two improvements to avoid the ``Unsupported
    authentication type`` bug observed in App Service logs:

    * we force the service connection to use the ``user_managed_identity``
      enum value instead of a raw string; and
    * we populate the connection configuration explicitly, leaving the
      remainder of ``agents_sdk_config`` untouched.
    """
    if config.use_anonymous_mode:
        return None

    # Prefer MicrosoftAppId; fall back to CONNECTIONS__...__CLIENTID for compatibility
    uami_client_id = (
        os.environ.get("MicrosoftAppId")
        or os.environ["CONNECTIONS__SERVICE_CONNECTION__SETTINGS__CLIENTID"]
    )

    # Build a ManagedIdentityCredential for the UAMI
    credential = ManagedIdentityCredential(client_id=uami_client_id)

    # construct an explicit AgentAuthConfiguration to guarantee we end up
    # with a real AuthTypes enum instead of a plain string.  The default
    # ``load_configuration_from_env`` logic simply assigns the raw string
    # value to ``AUTH_TYPE``, which then fails the equality check inside
    # ``msal_auth`` and produces the "Unsupported authentication type" error.
    from microsoft_agents.hosting.core.authorization.auth_types import AuthTypes
    from microsoft_agents.hosting.core.authorization.agent_auth_configuration import (
        AgentAuthConfiguration,
    )

    auth_cfg = AgentAuthConfiguration(
        auth_type=AuthTypes.user_managed_identity,
        client_id=uami_client_id,
        # tenant, scopes, etc. can be picked up from environment
        tenant_id=os.environ.get("CONNECTIONS__SERVICE_CONNECTION__SETTINGS__TENANTID"),
        scopes=(os.environ.get("CONNECTIONS__SERVICE_CONNECTION__SETTINGS__SCOPES") or "").split(","),
    )
    # debug output so we can confirm what the SDK will see at runtime
    print("[build_connection_manager] using auth config:", auth_cfg)

    # Only hand the minimal configuration dictionary to MsalConnectionManager.
    # other fields in ``agents_sdk_config`` (logging, agentapplication, etc.)
    # remain untouched and are later reused by the adapter/authorization.
    return MsalConnectionManager(
        credential=credential,
        connections_configurations={"SERVICE_CONNECTION": auth_cfg},
    )

def build_adapter(connection_manager: MsalConnectionManager | None) -> CloudAdapter:
    return CloudAdapter(connection_manager=connection_manager)

def build_authorization(
    storage: MemoryStorage, connection_manager: MsalConnectionManager | None, config: AppConfig
) -> Authorization | None:
    if config.use_anonymous_mode:
        return None
    return Authorization(storage, connection_manager, **config.agents_sdk_config)

def build_anonymous_claims_middleware(use_anonymous_mode: bool):
    @middleware
    async def anonymous_claims_middleware(request, handler):
        if use_anonymous_mode:
            request["claims_identity"] = ClaimsIdentity(
                {
                    AuthenticationConstants.AUDIENCE_CLAIM: "anonymous",
                    AuthenticationConstants.APP_ID_CLAIM: "anonymous-app",
                },
                False,
                "Anonymous",
            )
        return await handler(request)
    return anonymous_claims_middleware

# ----------------------------------------------------------------------
# Your Foundry agent
# ----------------------------------------------------------------------
def create_agent() -> Agent:
    """
    Creates your Foundry-backed agent that can call get_vm_price().
    Auth:
      - If AZURE_AI_API_KEY (or AZURE_INFERENCE_CREDENTIAL) is set -> uses key-based auth.
      - Else -> uses DefaultAzureCredential() (Managed Identity / App identity) to call Foundry.
    """
    project_endpoint = os.environ["AZURE_AI_PROJECT_ENDPOINT"]
    deployment_name = os.environ["AZURE_OPENAI_RESPONSES_DEPLOYMENT_NAME"]

    print("[create_agent] Endpoint:", os.environ["AZURE_AI_PROJECT_ENDPOINT"])
    print("[create_agent] Deployment:", os.environ["AZURE_OPENAI_RESPONSES_DEPLOYMENT_NAME"])
       
    client = AzureOpenAIResponsesClient(
        project_endpoint=project_endpoint,
        deployment_name=deployment_name,
        credential=ManagedIdentityCredential(client_id=os.environ["MANAGED_IDENTITY_CLIENT_ID"])
    )

    return client.as_agent(
        name="VmPricingAgent",
        instructions=(
            "You are an Azure VM pricing assistant. "
            "When asked about a SKU price in a region, call get_vm_price(sku, region). "
            "If the user gives a display region (like 'West Europe'), convert it to the ARM name ('westeurope'). "
            "Keep answers concise."
        ),
        tools=[get_vm_price],
    )

# ----------------------------------------------------------------------
# Web app (Bot Framework-style endpoint for Teams)
# ----------------------------------------------------------------------
def create_app(config: AppConfig) -> web.Application:
    middleware_fn = build_anonymous_claims_middleware(config.use_anonymous_mode)
    app = web.Application(middlewares=[middleware_fn])  # NOTE: plural 'middlewares'

    storage = MemoryStorage()
    agent = create_agent()
    connection_manager = build_connection_manager(config)
    adapter = build_adapter(connection_manager)
    authorization = build_authorization(storage, connection_manager, config)
    agent_app = AgentApplication[TurnState](storage=storage, adapter=adapter, authorization=authorization, **config.agents_sdk_config)

    @agent_app.activity("message")
    async def on_message(context: TurnContext, _: TurnState):
        user_message = (context.activity.text or "").strip()
        if not user_message:
            return
        # Run agent and send the text back
        result = await agent.run(user_message)
        await context.send_activity(result.text)

    async def health(_: web.Request) -> web.Response:
        return web.json_response({"status": "ok"})

    async def entry_point(req: web.Request) -> web.Response:
        return await start_agent_process(req, req.app["agent_app"], req.app["adapter"])

    app.add_routes([
        web.get("/api/health", health),
        web.get("/api/messages", lambda _: web.Response(status=200)),  # GET ping
        web.post("/api/messages", entry_point),                        # Bot Service posts here
    ])

    app["agent_app"] = agent_app
    app["adapter"] = adapter
    return app

def main() -> None:
    config = load_app_config()
    app = create_app(config)
    web.run_app(app, host="0.0.0.0", port=config.port)

if __name__ == "__main__":
    main()