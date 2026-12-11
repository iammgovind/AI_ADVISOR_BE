from sqlalchemy.orm import Session
from google import genai
from google.genai import types

from app.core.config import settings
from app.models.conversation import ConversationMessage
from app.services.agent import _build_financial_profile, get_market_data
from app.services.risk_agent import assess_risk
from app.services.savings_agent import plan_savings
from app.services.multi_agent import run_multi_agent
from app.services.chat import _load_history

MAX_ITERATIONS = 5

# ---------------------------------------------------------------------------
# Tool declarations — Gemini decides when to call these
# ---------------------------------------------------------------------------
_NO_PARAMS = types.Schema(type=types.Type.OBJECT)

_TOOL_DECLARATIONS = types.Tool(function_declarations=[
    types.FunctionDeclaration(
        name="get_portfolio",
        description="Get user's investment portfolio: holdings, current value, profit/loss, diversification",
        parameters=_NO_PARAMS,
    ),
    types.FunctionDeclaration(
        name="get_budget_status",
        description="Get monthly budget vs actual spending, savings capacity, goal-wise saving plans",
        parameters=_NO_PARAMS,
    ),
    types.FunctionDeclaration(
        name="get_risk_profile",
        description="Assess user's financial risk level: conservative/moderate/aggressive with recommended allocation",
        parameters=_NO_PARAMS,
    ),
    types.FunctionDeclaration(
        name="get_market_data",
        description="Get live stock or ETF price, PE ratio, 52-week high/low for a given symbol",
        parameters=types.Schema(
            type=types.Type.OBJECT,
            properties={
                "symbol": types.Schema(
                    type=types.Type.STRING,
                    description="NSE/BSE ticker symbol e.g. RELIANCE.NS, HDFCBANK.NS, GOLDBEES.NS",
                )
            },
            required=["symbol"],
        ),
    ),
    types.FunctionDeclaration(
        name="get_goals",
        description="Get user's active financial goals with progress percentage and monthly savings needed",
        parameters=_NO_PARAMS,
    ),
    types.FunctionDeclaration(
        name="get_expense_summary",
        description="Get this month's total expenses and top spending categories",
        parameters=_NO_PARAMS,
    ),
    types.FunctionDeclaration(
        name="run_full_analysis",
        description="Run complete multi-agent financial health analysis with prioritized recommendations",
        parameters=_NO_PARAMS,
    ),
])


# ---------------------------------------------------------------------------
# Tool executor — maps tool name to actual service call
# ---------------------------------------------------------------------------
def _execute_tool(name: str, args: dict, db: Session, user_id, profile: dict) -> dict:
    match name:
        case "get_portfolio":
            return profile["portfolio"]
        case "get_budget_status":
            return plan_savings(db, user_id)
        case "get_risk_profile":
            return assess_risk(db, user_id)
        case "get_market_data":
            return get_market_data(args.get("symbol", ""))
        case "get_goals":
            return {"active_goals": profile["active_goals"]}
        case "get_expense_summary":
            return {
                "monthly_expense": profile["monthly_expense"],
                "top_categories": profile["top_expense_categories"],
                "budget_utilization_pct": profile["budget_utilization_pct"],
            }
        case "run_full_analysis":
            return run_multi_agent(db, user_id)
        case _:
            return {"error": f"unknown tool: {name}"}


# ---------------------------------------------------------------------------
# ReAct loop
# ---------------------------------------------------------------------------
def react_chat(db: Session, user_id, message: str) -> dict:
    client = genai.Client(api_key=settings.GEMINI_API_KEY)
    history = _load_history(db, user_id)
    reasoning_trace: list[dict] = []
    profile = _build_financial_profile(db, user_id)  # fetch once, reuse across tool calls

    history_text = "\n".join(f"{m.role.capitalize()}: {m.content}" for m in history[-10:])

    system_prompt = (
        "You are a personal financial advisor AI for Indian users. "
        "Always use ₹ (INR) for monetary values, never $ or USD. "
        "You have tools to fetch the user's real financial data — use them instead of guessing. "
        "Only call tools you actually need. Think step by step."
    )

    contents: list = [
        types.Content(role="user", parts=[types.Part(text=(
            f"{system_prompt}\n\n"
            f"Conversation history:\n{history_text}\n\n"
            f"User: {message}"
        ))])
    ]

    _MODELS = ["gemini-2.5-flash", "gemini-2.5-flash-lite", "gemini-3.5-flash", "gemini-flash-latest"]

    step = 0
    for _ in range(MAX_ITERATIONS):
        step += 1
        response = None
        for model in _MODELS:
            try:
                response = client.models.generate_content(
                    model=model,
                    contents=contents,
                    config=types.GenerateContentConfig(
                        tools=[_TOOL_DECLARATIONS],
                        tool_config=types.ToolConfig(
                            function_calling_config=types.FunctionCallingConfig(mode="AUTO")
                        ),
                    ),
                )
                break
            except Exception:
                continue
        if response is None:
            return {
                "reply": "AI service is temporarily unavailable. Please try again in a moment.",
                "reasoning_trace": reasoning_trace,
                "tools_used": [],
            }

        part = response.candidates[0].content.parts[0]

        # Gemini wants to call a tool
        if part.function_call:
            fn = part.function_call
            tool_args = dict(fn.args) if fn.args else {}

            reasoning_trace.append({
                "step": step,
                "thought": f"Calling {fn.name} to get required data",
                "tool": fn.name,
                "args": tool_args,
            })

            result = _execute_tool(fn.name, tool_args, db, user_id, profile)

            contents.append(types.Content(role="model", parts=[part]))
            contents.append(types.Content(
                role="user",
                parts=[types.Part(
                    function_response=types.FunctionResponse(
                        name=fn.name,
                        response={"result": result},
                    )
                )],
            ))

        # Gemini produced final answer
        else:
            final_reply = part.text

            reasoning_trace.append({
                "step": step,
                "thought": "Sufficient data collected, generating final answer",
                "tool": None,
            })

            db.add(ConversationMessage(user_id=user_id, role="user", content=message))
            db.add(ConversationMessage(user_id=user_id, role="model", content=final_reply))
            db.commit()

            return {
                "reply": final_reply,
                "reasoning_trace": reasoning_trace,
                "tools_used": [t["tool"] for t in reasoning_trace if t["tool"]],
            }

    return {
        "reply": "I wasn't able to complete the analysis. Please try rephrasing.",
        "reasoning_trace": reasoning_trace,
        "tools_used": [],
    }
