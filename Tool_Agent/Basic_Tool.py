# Copyright (c) Microsoft. All rights reserved.

import asyncio
import os
from random import randint
from typing import Annotated

from agent_framework import tool
from agent_framework.azure import AzureOpenAIResponsesClient
from azure.identity import AzureCliCredential
from dotenv import load_dotenv
from pydantic import Field

# Load environment variables from .env file
load_dotenv()

"""
Add Tools — Give your agent a function tool

This sample shows how to define a function tool with the @tool decorator
and wire it into an agent so the model can call it.

Environment variables:
  AZURE_AI_PROJECT_ENDPOINT        — Your Azure AI Foundry project endpoint
  AZURE_OPENAI_RESPONSES_DEPLOYMENT_NAME — Model deployment name (e.g. gpt-4o)
"""


# <define_tool>
# NOTE: approval_mode="never_require" is for sample brevity.
# Use "always_require" in production for user confirmation before tool execution.
@tool(approval_mode="never_require")
def get_weather(
    location: Annotated[str, Field(description="The location to get the weather for.")],
) -> str:
    print("Tool: get_weather called with location:", location)
    """Get the weather for a given location."""
    conditions = ["sunny", "cloudy", "rainy", "stormy"]
    return f"The weather in {location} is {conditions[randint(0, 3)]} with a high of {randint(10, 30)}°C."


@tool(approval_mode="never_require")
def convert_temperature_celsius(
    temperature: Annotated[float, Field(description="The temperature value in Celsius.")],
    target_unit: Annotated[str, Field(description="The target unit to convert to: 'fahrenheit' or 'kelvin'.")],
) -> str:
    print(f"Tool: convert_temperature_celsius called with temperature: {temperature}°C, target_unit: {target_unit}")
    """Convert temperature from Celsius to Fahrenheit or Kelvin."""
    if target_unit.lower() == "fahrenheit":
        converted = (temperature * 9/5) + 32
        return f"{temperature}°C is equal to {converted:.2f}°F (Fahrenheit)"
    elif target_unit.lower() == "kelvin":
        converted = temperature + 273.15
        return f"{temperature}°C is equal to {converted:.2f}K (Kelvin)"
    else:
        return f"Error: Invalid target unit '{target_unit}'. Please use 'fahrenheit' or 'kelvin'."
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
        name="WeatherAgent",
        instructions="You are a helpful weather agent. Use the get_weather tool to answer questions.",
        tools=get_weather,
    )
    # </create_agent_with_tools>

    # <run_agent>
    result = await agent.run("What's the weather like in Seattle?")
    print(f"Agent: {result}")
    # </run_agent>


if __name__ == "__main__":
    asyncio.run(main())