"""CDK application entry point.

Usage::

    cd infra
    python -m venv .venv && .venv/Scripts/pip install -r requirements.txt
    cdk bootstrap
    cdk deploy --context stage=dev

Context keys (see ``cdk.json``):
    stage                 deployment stage name, also the API stage (default: dev)
    enableOpenSearch      deploy a managed OpenSearch domain (default: true)
    enableGroundingCheck  add contextual-grounding filters to the guardrail
"""

import os

import aws_cdk as cdk
from aws_cdk import Tags

from stacks.assistant_stack import AssistantStack

app = cdk.App(outdir=os.path.join(os.path.dirname(os.path.abspath(__file__)), "cdk.out"))

stage = str(app.node.try_get_context("stage") or "dev")
stack_suffix = "".join(ch if ch.isalnum() else "-" for ch in stage)

stack = AssistantStack(
    app,
    f"EnterpriseKnowledgeAssistant-{stack_suffix}",
    stack_name=f"enterprise-knowledge-assistant-{stack_suffix}",
    description="Enterprise GenAI knowledge assistant: RAG, routing, guardrails, evaluation, monitoring.",
    env=cdk.Environment(
        account=os.getenv("CDK_DEFAULT_ACCOUNT"),
        region=os.getenv("CDK_DEFAULT_REGION") or "us-east-1",
    ),
)

Tags.of(stack).add("Project", "genai-knowledge-assistant")
Tags.of(stack).add("Stage", stage)
Tags.of(stack).add("ManagedBy", "cdk")

app.synth()
