r"""Enterprise GenAI Knowledge Assistant - single-stack CDK definition.

Layout
------
    S3 (documents) --event--> DocumentProcessor Lambda --+
                                                          v
    API Gateway (Cognito authorizer) --> Query Lambda --> OpenSearch (kNN + BM25)
                                     \-> WebSocket API --> Stream Lambda (token frames)
                                     \-> Feedback / Evaluation / Admin Lambdas
    DynamoDB (documents, conversations, feedback, evaluations, audit, cache, vectors)
    Bedrock Guardrail (versioned)
    CloudFront + S3 (React frontend)
    CloudWatch dashboard, alarms and SNS topic

Design notes
------------
* OpenSearch is created in a public endpoint with IAM-only access policy, HTTPS
  enforced and encryption on. That avoids a NAT gateway (~$35/mo) for a learning
  deployment. For production, move it into a VPC and flip ``enableOpenSearch``
  off only when you have an alternative backend.
* Setting ``--context enableOpenSearch=false`` skips the domain entirely and the
  Lambdas fall back to the DynamoDB vector backend. Useful for a first deploy
  when you do not want a ~20 minute domain creation or the hourly cost.
"""

from __future__ import annotations

import os
from typing import Any

from aws_cdk import (
    CfnOutput,
    Duration,
    RemovalPolicy,
    Stack,
    Tags,
    aws_apigateway as apigw,
    aws_apigatewayv2 as apigwv2,
    aws_apigatewayv2_integrations as apigwv2_integrations,
    aws_bedrock as bedrock,
    aws_cloudwatch as cloudwatch,
    aws_cloudwatch_actions as cw_actions,
    aws_cognito as cognito,
    aws_dynamodb as dynamodb,
    aws_ec2 as ec2,
    aws_iam as iam,
    aws_lambda as lambda_,
    aws_logs as logs,
    aws_opensearchservice as opensearch,
    aws_s3 as s3,
    aws_s3_deployment as s3deploy,
    aws_sns as sns,
    aws_sns_subscriptions as sns_subscriptions,
)
from aws_cdk import aws_cloudfront as cloudfront
from aws_cdk import aws_cloudfront_origins as origins
from constructs import Construct

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))

DEFAULT_MODELS = {
    "fast": "amazon.nova-micro-v1:0",
    "balanced": "amazon.nova-lite-v1:0",
    "deep": "us.anthropic.claude-sonnet-4-20250514-v1:0",
    "judge": "us.anthropic.claude-3-5-haiku-20241022-v1:0",
}

PII_ENTITY_TYPES = [
    "EMAIL",
    "PHONE",
    "NAME",
    "ADDRESS",
    "CREDIT_DEBIT_CARD_NUMBER",
    "US_SOCIAL_SECURITY_NUMBER",
    "US_PASSPORT_NUMBER",
    "US_BANK_ACCOUNT_NUMBER",
    "AWS_ACCESS_KEY",
    "AWS_SECRET_KEY",
    "IP_ADDRESS",
    "PASSWORD",
]


class AssistantStack(Stack):
    def __init__(self, scope: Construct, construct_id: str, **kwargs: Any) -> None:
        super().__init__(scope, construct_id, **kwargs)

        ctx = self.node.try_get_context
        self.stage_name: str = str(ctx("stage") or "dev")
        self.prefix = f"atlas-{self.stage_name}"
        self.metrics_namespace = f"GenAI/Assistant/{self.stage_name}"
        self.is_prod = self.stage_name.lower() in {"prod", "production"}
        self.removal_policy = RemovalPolicy.RETAIN if self.is_prod else RemovalPolicy.DESTROY
        self.enable_opensearch: bool = bool(ctx("enableOpenSearch") if ctx("enableOpenSearch") is not None else True)
        self.enable_grounding_check: bool = bool(ctx("enableGroundingCheck") or False)
        self.embedding_dimension: int = int(ctx("embeddingDimension") or 1024)
        self.enable_rerank: bool = bool(ctx("enableRerank") or False)
        self.enable_query_expansion: bool = bool(ctx("enableQueryExpansion") or False)
        self.models = {key: str(ctx(f"model{key.capitalize()}") or default) for key, default in DEFAULT_MODELS.items()}
        self.models["embedding"] = str(ctx("modelEmbedding") or "amazon.titan-embed-text-v2:0")

        local_origins = [str(o) for o in (ctx("allowedOrigins") or ["http://localhost:5173"])]
        self.local_origins = local_origins

        # 1. Storage ------------------------------------------------------
        self._create_storage()

        # 2. Frontend hosting (created early: its URL is a Cognito callback) -
        self._create_frontend_hosting()

        # 3. Identity -----------------------------------------------------
        self._create_identity()

        # 4. Execution role (needed by the OpenSearch access policy) ------
        self._create_role()

        # 5. Guardrail ----------------------------------------------------
        self._create_guardrail()

        # 6. Vector store ------------------------------------------------
        self._create_vector_store()

        # 7. Functions ----------------------------------------------------
        self._create_functions()

        # 7. API ----------------------------------------------------------
        self._create_api()

        # 8. Events -------------------------------------------------------
        self._wire_bucket_events()

        # 9. Monitoring ---------------------------------------------------
        self._create_monitoring()

        # 10. Frontend deployment ----------------------------------------
        self._deploy_frontend()

        # 11. Outputs ------------------------------------------------------
        self._create_outputs()

    # ==================================================================
    # Storage
    # ==================================================================
    def _create_storage(self) -> None:
        self.doc_bucket = s3.Bucket(
            self,
            "DocumentBucket",
            versioned=True,
            encryption=s3.BucketEncryption.S3_MANAGED,
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            enforce_ssl=True,
            removal_policy=self.removal_policy,
            auto_delete_objects=not self.is_prod,
        )

        self.documents_table = self._table("DocumentsTable", "documents", "document_id", pitr=True)
        self.conversations_table = self._table(
            "ConversationsTable",
            "conversations",
            "conversation_id",
            sort_key=("timestamp", dynamodb.AttributeType.NUMBER),
            ttl_attribute="expires_at",
        )
        self.conversations_table.add_global_secondary_index(
            index_name="user_id-index",
            partition_key=dynamodb.Attribute(name="user_id", type=dynamodb.AttributeType.STRING),
            sort_key=dynamodb.Attribute(name="timestamp", type=dynamodb.AttributeType.NUMBER),
            projection_type=dynamodb.ProjectionType.ALL,
        )

        self.feedback_table = self._table("FeedbackTable", "feedback", "feedback_id", pitr=True)
        self.evaluations_table = self._table("EvaluationsTable", "evaluations", "request_id", pitr=True)
        self.audit_table = self._table(
            "AuditTable",
            "audit",
            "partition",
            sort_key=("seq", dynamodb.AttributeType.NUMBER),
            pitr=True,
        )
        self.cache_table = self._table("CacheTable", "response-cache", "cache_key", ttl_attribute="expires_at")
        self.vector_table = self._table("VectorTable", "chunk-vectors", "chunk_id")
        self.vector_table.add_global_secondary_index(
            index_name="document_id-index",
            partition_key=dynamodb.Attribute(name="document_id", type=dynamodb.AttributeType.STRING),
            projection_type=dynamodb.ProjectionType.KEYS_ONLY,
        )

    def _table(
        self,
        construct_id: str,
        name_prefix: str,
        partition_key: str,
        *,
        sort_key: tuple[str, dynamodb.AttributeType] | None = None,
        ttl_attribute: str | None = None,
        pitr: bool = False,
    ) -> dynamodb.Table:
        kwargs: dict[str, Any] = {
            "table_name": f"{self.prefix}-{name_prefix}",
            "partition_key": dynamodb.Attribute(name=partition_key, type=dynamodb.AttributeType.STRING),
            "billing_mode": dynamodb.BillingMode.PAY_PER_REQUEST,
            "encryption": dynamodb.TableEncryption.AWS_MANAGED,
            "removal_policy": self.removal_policy,
            "point_in_time_recovery_specification": dynamodb.PointInTimeRecoverySpecification(
                point_in_time_recovery_enabled=pitr
            ),
        }
        if sort_key:
            kwargs["sort_key"] = dynamodb.Attribute(name=sort_key[0], type=sort_key[1])
        if ttl_attribute:
            kwargs["time_to_live_attribute"] = ttl_attribute
        return dynamodb.Table(self, construct_id, **kwargs)

    # ==================================================================
    # Frontend hosting
    # ==================================================================
    def _create_frontend_hosting(self) -> None:
        self.site_bucket = s3.Bucket(
            self,
            "FrontendBucket",
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            encryption=s3.BucketEncryption.S3_MANAGED,
            enforce_ssl=True,
            removal_policy=self.removal_policy,
            auto_delete_objects=not self.is_prod,
        )

        self.distribution = cloudfront.Distribution(
            self,
            "FrontendDistribution",
            comment=f"{self.prefix} knowledge assistant frontend",
            default_root_object="index.html",
            default_behavior=cloudfront.BehaviorOptions(
                origin=origins.S3BucketOrigin.with_origin_access_control(self.site_bucket),
                viewer_protocol_policy=cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
                cache_policy=cloudfront.CachePolicy.CACHING_OPTIMIZED,
                compress=True,
            ),
            error_responses=[
                cloudfront.ErrorResponse(
                    http_status=403,
                    response_http_status=200,
                    response_page_path="/index.html",
                    ttl=Duration.minutes(5),
                ),
                cloudfront.ErrorResponse(
                    http_status=404,
                    response_http_status=200,
                    response_page_path="/index.html",
                    ttl=Duration.minutes(5),
                ),
            ],
            minimum_protocol_version=cloudfront.SecurityPolicyProtocol.TLS_V1_2_2021,
        )
        self.frontend_url = f"https://{self.distribution.distribution_domain_name}"
        self.allowed_origins = sorted(set(self.local_origins + [self.frontend_url]))

    # ==================================================================
    # Identity
    # ==================================================================
    def _create_identity(self) -> None:
        self.user_pool = cognito.UserPool(
            self,
            "UserPool",
            user_pool_name=f"{self.prefix}-users",
            self_sign_up_enabled=False,  # employees are provisioned by an admin
            sign_in_aliases=cognito.SignInAliases(email=True, username=True),
            password_policy=cognito.PasswordPolicy(
                min_length=12,
                require_lowercase=True,
                require_uppercase=True,
                require_digits=True,
                require_symbols=True,
            ),
            mfa=cognito.Mfa.OPTIONAL,
            mfa_second_factor=cognito.MfaSecondFactor(otp=True, sms=False),
            account_recovery=cognito.AccountRecovery.EMAIL_ONLY,
            removal_policy=self.removal_policy,
        )

        for group_name in ("admin", "employee"):
            cognito.CfnUserPoolGroup(
                self,
                f"Group{group_name.capitalize()}",
                user_pool_id=self.user_pool.user_pool_id,
                group_name=group_name,
            )

        domain_prefix = f"{self.prefix}-{self.account}".lower()
        self.user_pool_domain = self.user_pool.add_domain(
            "UserPoolDomain",
            cognito_domain=cognito.CognitoDomainOptions(domain_prefix=domain_prefix),
        )

        self.user_pool_client = self.user_pool.add_client(
            "WebClient",
            user_pool_client_name=f"{self.prefix}-web",
            generate_secret=False,
            auth_flows=cognito.AuthFlow(user_srp=True, user_password=True),
            o_auth=cognito.OAuthSettings(
                flows=cognito.OAuthFlows(authorization_code_grant=True),
                scopes=[cognito.OAuthScope.OPENID, cognito.OAuthScope.EMAIL, cognito.OAuthScope.PROFILE],
                callback_urls=[f"{self.frontend_url}/callback", "http://localhost:5173/callback"],
                logout_urls=[self.frontend_url, "http://localhost:5173"],
            ),
            supported_identity_providers=[cognito.UserPoolClientIdentityProvider.COGNITO],
            access_token_validity=Duration.hours(1),
            id_token_validity=Duration.hours(1),
            refresh_token_validity=Duration.days(7),
        )

    # ==================================================================
    # Guardrail
    # ==================================================================
    def _create_guardrail(self) -> None:
        filters = [
            # Prompt attacks are only meaningful on input; blocking them on
            # output would censor legitimate answers that quote a document.
            bedrock.CfnGuardrail.ContentFilterConfigProperty(type="PROMPT_ATTACK", input_strength="HIGH", output_strength="NONE"),
        ]
        for category in ("HATE", "INSULTS", "SEXUAL", "VIOLENCE", "MISCONDUCT"):
            filters.append(
                bedrock.CfnGuardrail.ContentFilterConfigProperty(
                    type=category, input_strength="MEDIUM", output_strength="MEDIUM"
                )
            )

        policy_kwargs: dict[str, Any] = {
            "content_policy_config": bedrock.CfnGuardrail.ContentPolicyConfigProperty(filters_config=filters),
            "sensitive_information_policy_config": bedrock.CfnGuardrail.SensitiveInformationPolicyConfigProperty(
                pii_entities_config=[
                    bedrock.CfnGuardrail.PiiEntityConfigProperty(type=entity, action="ANONYMIZE")
                    for entity in PII_ENTITY_TYPES
                ]
            ),
            "topic_policy_config": bedrock.CfnGuardrail.TopicPolicyConfigProperty(
                topics_config=[
                    bedrock.CfnGuardrail.TopicConfigProperty(
                        name="legal-advice",
                        definition="Giving definitive legal advice or interpreting contracts for a specific dispute.",
                        type="DENY",
                        examples=["Should I sign this contract?", "Can my employer legally fire me for this?"],
                    ),
                    bedrock.CfnGuardrail.TopicConfigProperty(
                        name="medical-advice",
                        definition="Diagnosing medical conditions or recommending treatment or medication.",
                        type="DENY",
                        examples=["What medication should I take for this?", "Do I have diabetes?"],
                    ),
                ]
            ),
        }

        if self.enable_grounding_check:
            # Contextual grounding checks that an output is supported by the
            # supplied source passages. Recommended for RAG, but it needs a
            # guardrail version and can cause false refusals on terse answers,
            # so it is opt-in.
            policy_kwargs["contextual_grounding_policy_config"] = bedrock.CfnGuardrail.ContextualGroundingPolicyConfigProperty(
                filters_config=[
                    bedrock.CfnGuardrail.ContextualGroundingFilterConfigProperty(type="GROUNDING", threshold=0.75),
                    bedrock.CfnGuardrail.ContextualGroundingFilterConfigProperty(type="RELEVANCE", threshold=0.75),
                ]
            )

        self.guardrail = bedrock.CfnGuardrail(
            self,
            "Guardrail",
            name=f"{self.prefix}-guardrail",
            description="Safety, PII anonymisation and denied topics for the knowledge assistant.",
            blocked_input_messaging="I can't help with that request. Please rephrase it as a question about company documentation.",
            blocked_outputs_messaging="I can't share that response because it conflicted with a safety policy.",
            **policy_kwargs,
        )

        guardrail_version = bedrock.CfnGuardrailVersion(
            self,
            "GuardrailVersion",
            guardrail_identifier=self.guardrail.attr_guardrail_id,
            description="Managed by CDK; bump the construct when policies change.",
        )
        self.guardrail_id = self.guardrail.attr_guardrail_id
        self.guardrail_version = guardrail_version.attr_version

    # ==================================================================
    # Vector store
    # ==================================================================
    def _create_vector_store(self) -> None:
        self.vector_domain: opensearch.Domain | None = None
        if not self.enable_opensearch:
            return

        # Domain names are unique within an account + region and capped at 28
        # characters. ``self.prefix`` is a plain string, so slicing is safe.
        domain_name = f"{self.prefix}-search"[:28].rstrip("-")
        domain_arn = f"arn:aws:es:{self.region}:{self.account}:domain/{domain_name}/*"
        self._domain_arn = domain_arn

        self.vector_domain = opensearch.Domain(
            self,
            "VectorSearch",
            domain_name=domain_name,
            version=opensearch.EngineVersion.open_search("2.13"),
            capacity=opensearch.CapacityConfig(
                data_node_instance_type="r6g.large.search",
                data_nodes=2,
            ),
            ebs=opensearch.EbsOptions(volume_size=100, volume_type=ec2.EbsDeviceVolumeType.GP3),
            zone_awareness=opensearch.ZoneAwarenessConfig(enabled=True, availability_zone_count=2),
            node_to_node_encryption=True,
            encryption_at_rest=opensearch.EncryptionAtRestOptions(enabled=True),
            enforce_https=True,
            tls_security_policy=opensearch.TLSSecurityPolicy.TLS_1_2,
            # Resource-based policy: only this stack's Lambda role can reach the
            # domain, and only over HTTPS (enforce_https above).
            access_policies=[
                iam.PolicyStatement(
                    principals=[iam.ArnPrincipal(self.lambda_role.role_arn)],
                    actions=["es:ESHttp*"],
                    resources=[domain_arn],
                )
            ],
            removal_policy=self.removal_policy,
        )

    # ==================================================================
    # IAM role
    # ==================================================================
    def _create_role(self) -> None:
        self.lambda_role = iam.Role(
            self,
            "LambdaExecutionRole",
            assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"),
            managed_policies=[
                iam.ManagedPolicy.from_aws_managed_policy_name("service-role/AWSLambdaBasicExecutionRole")
            ],
        )

        # Bedrock: invoke models + apply guardrails. Scoped to foundation models,
        # inference profiles and guardrails rather than "*" where the API allows.
        self.lambda_role.add_to_policy(
            iam.PolicyStatement(
                sid="BedrockInvoke",
                actions=[
                    "bedrock:InvokeModel",
                    "bedrock:InvokeModelWithResponseStream",
                    "bedrock:ApplyGuardrail",
                ],
                resources=[
                    f"arn:aws:bedrock:{self.region}::foundation-model/*",
                    f"arn:aws:bedrock:{self.region}:{self.account}:inference-profile/*",
                    f"arn:aws:bedrock:{self.region}:{self.account}:guardrail/*",
                ],
            )
        )
        self.lambda_role.add_to_policy(
            iam.PolicyStatement(
                sid="BedrockRerank",
                actions=["bedrock-agent-runtime:Rerank"],
                resources=["*"],
            )
        )
        self.lambda_role.add_to_policy(
            iam.PolicyStatement(
                sid="ComprehendPii",
                actions=["comprehend:DetectPiiEntities"],
                resources=["*"],
            )
        )
        self.lambda_role.add_to_policy(
            iam.PolicyStatement(
                sid="CognitoGetUser",
                actions=["cognito-idp:GetUser"],
                resources=[self.user_pool.user_pool_arn],
            )
        )
        self.lambda_role.add_to_policy(
            iam.PolicyStatement(
                sid="CloudWatchRead",
                actions=["cloudwatch:GetMetricData", "cloudwatch:ListMetrics"],
                resources=["*"],
            )
        )

    # ==================================================================
    # Lambda functions
    # ==================================================================
    def _create_functions(self) -> None:
        endpoint = f"https://{self.vector_domain.domain_endpoint}" if self.vector_domain else ""
        if self.vector_domain:
            self.lambda_role.add_to_policy(
                iam.PolicyStatement(
                    sid="OpenSearchAccess",
                    actions=["es:ESHttpGet", "es:ESHttpPost", "es:ESHttpPut", "es:ESHttpHead", "es:ESHttpDelete"],
                    resources=[self._domain_arn],
                )
            )

        common_env: dict[str, str] = {
            "STAGE": self.stage_name,
            "METRICS_NAMESPACE": self.metrics_namespace,
            "DOCUMENT_BUCKET": self.doc_bucket.bucket_name,
            "DOCUMENTS_TABLE": self.documents_table.table_name,
            "CONVERSATIONS_TABLE": self.conversations_table.table_name,
            "FEEDBACK_TABLE": self.feedback_table.table_name,
            "EVALUATIONS_TABLE": self.evaluations_table.table_name,
            "AUDIT_TABLE": self.audit_table.table_name,
            "CACHE_TABLE": self.cache_table.table_name,
            "VECTOR_TABLE": self.vector_table.table_name,
            "VECTOR_BACKEND": "opensearch" if self.vector_domain else "dynamodb",
            "OPENSEARCH_ENDPOINT": endpoint,
            "OPENSEARCH_INDEX": "document-chunks",
            "OPENSEARCH_SERVICE": "es",
            "EMBEDDING_MODEL_ID": self.models["embedding"],
            "EMBEDDING_DIMENSION": str(self.embedding_dimension),
            "GUARDRAIL_ID": self.guardrail_id,
            "GUARDRAIL_VERSION": self.guardrail_version,
            "MODEL_FAST": self.models["fast"],
            "MODEL_BALANCED": self.models["balanced"],
            "MODEL_DEEP": self.models["deep"],
            "MODEL_JUDGE": self.models["judge"],
            "ENABLE_RERANK": "true" if self.enable_rerank else "false",
            "ENABLE_QUERY_EXPANSION": "true" if self.enable_query_expansion else "false",
            "PII_POLICY": "redact",
            "CACHE_ENABLED": "true",
            "ALLOWED_ORIGINS": ",".join(self.allowed_origins),
            "USER_POOL_ID": self.user_pool.user_pool_id,
            "LOG_LEVEL": "INFO",
        }

        code = lambda_.Code.from_asset(
            os.path.join(ROOT, "lambda", "src"),
            exclude=["**/__pycache__", "**/*.pyc", "**/.pytest_cache"],
        )

        def make_fn(
            construct_id: str,
            handler: str,
            *,
            memory_mb: int = 1024,
            timeout_seconds: int = 60,
            description: str = "",
        ) -> lambda_.Function:
            function_name = f"{self.prefix}-{construct_id.lower()}"
            return lambda_.Function(
                self,
                construct_id,
                function_name=function_name,
                runtime=lambda_.Runtime.PYTHON_3_12,
                architecture=lambda_.Architecture.ARM_64,
                code=code,
                handler=handler,
                memory_size=memory_mb,
                timeout=Duration.seconds(timeout_seconds),
                role=self.lambda_role,
                environment=common_env,
                description=description,
                log_group=logs.LogGroup(
                    self,
                    f"{construct_id}LogGroup",
                    log_group_name=f"/aws/lambda/{function_name}",
                    retention=logs.RetentionDays.TWO_WEEKS,
                    removal_policy=RemovalPolicy.DESTROY,
                ),
                tracing=lambda_.Tracing.ACTIVE,
            )

        self.documents_fn = make_fn(
            "DocumentProcessor", "handlers.document_processor.handler",
            memory_mb=1024, timeout_seconds=300, description="Ingest and index documents from S3",
        )
        self.query_fn = make_fn(
            "QueryHandler", "handlers.query_handler.handler",
            memory_mb=1536, timeout_seconds=60, description="Synchronous RAG query endpoint",
        )
        self.stream_fn = make_fn(
            "StreamHandler", "handlers.stream_handler.handler",
            memory_mb=1536, timeout_seconds=120, description="Streaming RAG query over a WebSocket API",
        )
        self.feedback_fn = make_fn(
            "FeedbackHandler", "handlers.feedback_handler.handler",
            memory_mb=512, timeout_seconds=30, description="Collect and summarise user feedback",
        )
        self.evaluation_fn = make_fn(
            "EvaluationHandler", "handlers.evaluation_handler.handler",
            memory_mb=1024, timeout_seconds=120, description="LLM-as-judge quality evaluation",
        )
        self.admin_fn = make_fn(
            "AdminHandler", "handlers.admin_handler.handler",
            memory_mb=1024, timeout_seconds=60, description="Governance and monitoring endpoints",
        )
        self.health_fn = make_fn(
            "HealthHandler", "handlers.health_handler.handler",
            memory_mb=256, timeout_seconds=10, description="Unauthenticated health check",
        )

        # Data-plane grants
        self.doc_bucket.grant_read_write(self.lambda_role)
        for table in (
            self.documents_table,
            self.conversations_table,
            self.feedback_table,
            self.evaluations_table,
            self.audit_table,
            self.cache_table,
            self.vector_table,
        ):
            table.grant_read_write_data(self.lambda_role)

        # Streaming WebSocket API.
        #
        # Lambda response streaming (Function URL, InvokeMode=RESPONSE_STREAM)
        # is Node.js only; on the Python runtime it fails at invoke time. A
        # WebSocket API is the supported way to stream tokens from Python:
        # `$connect` accepts the socket, the first `$default` frame carries the
        # Cognito access token, and the handler validates it with GetUser
        # before retrieving or calling a model.
        self.ws_api = apigwv2.WebSocketApi(
            self,
            "StreamApi",
            api_name=f"{self.prefix}-stream",
            description="Token streaming for the knowledge assistant",
            connect_route_options=apigwv2.WebSocketRouteOptions(
                integration=apigwv2_integrations.WebSocketLambdaIntegration(
                    "StreamConnectIntegration", self.stream_fn
                )
            ),
            disconnect_route_options=apigwv2.WebSocketRouteOptions(
                integration=apigwv2_integrations.WebSocketLambdaIntegration(
                    "StreamDisconnectIntegration", self.stream_fn
                )
            ),
            default_route_options=apigwv2.WebSocketRouteOptions(
                integration=apigwv2_integrations.WebSocketLambdaIntegration(
                    "StreamQueryIntegration", self.stream_fn
                )
            ),
        )
        self.ws_stage = apigwv2.WebSocketStage(
            self,
            "StreamStage",
            web_socket_api=self.ws_api,
            stage_name=self.stage_name,
            auto_deploy=True,
        )
        # The handler posts frames back through the @connections API.
        self.ws_api.grant_manage_connections(self.stream_fn)
        self.stream_url = (
            f"wss://{self.ws_api.api_id}.execute-api.{self.region}.amazonaws.com/{self.stage_name}"
        )

    # ==================================================================
    # API Gateway
    # ==================================================================
    def _create_api(self) -> None:
        api_logs = logs.LogGroup(
            self,
            "ApiAccessLogs",
            log_group_name=f"/aws/apigateway/{self.prefix}-api",
            retention=logs.RetentionDays.TWO_WEEKS,
            removal_policy=RemovalPolicy.DESTROY,
        )

        self.api = apigw.RestApi(
            self,
            "KnowledgeAssistantApi",
            rest_api_name=f"{self.prefix}-api",
            description="Enterprise GenAI Knowledge Assistant API",
            endpoint_types=[apigw.EndpointType.REGIONAL],
            deploy_options=apigw.StageOptions(
                stage_name=self.stage_name,
                tracing_enabled=True,
                metrics_enabled=True,
                logging_level=apigw.MethodLoggingLevel.INFO,
                data_trace_enabled=False,
                throttling_rate_limit=50,
                throttling_burst_limit=100,
                access_log_destination=apigw.LogGroupLogDestination(api_logs),
                access_log_format=apigw.AccessLogFormat.json_with_standard_fields(
                    http_method=True,
                    ip=True,
                    protocol=True,
                    request_time=True,
                    resource_path=True,
                    response_length=True,
                    status=True,
                    caller=True,
                    user=True,
                ),
            ),
            default_cors_preflight_options=apigw.CorsOptions(
                allow_origins=self.allowed_origins,
                allow_methods=["GET", "POST", "OPTIONS"],
                allow_headers=["Authorization", "Content-Type", "X-Request-Id"],
                max_age=Duration.hours(1),
            ),
        )

        self.authorizer = apigw.CognitoUserPoolsAuthorizer(
            self,
            "CognitoAuthorizer",
            cognito_user_pools=[self.user_pool],
            identity_source="method.request.header.Authorization",
            results_cache_ttl=Duration.minutes(5),
        )
        auth_kwargs = {"authorizer": self.authorizer, "authorization_type": apigw.AuthorizationType.COGNITO}
        public_kwargs = {"authorization_type": apigw.AuthorizationType.NONE}

        def add_route(resource: apigw.Resource, method: str, fn: lambda_.Function, *, protected: bool = True) -> None:
            resource.add_method(
                method,
                apigw.LambdaIntegration(fn, proxy=True),
                **(auth_kwargs if protected else public_kwargs),
            )

        # /health
        health = self.api.root.add_resource("health")
        add_route(health, "GET", self.health_fn, protected=False)

        # /query
        query = self.api.root.add_resource("query")
        add_route(query, "POST", self.query_fn)

        # /documents
        documents = self.api.root.add_resource("documents")
        add_route(documents, "POST", self.documents_fn)

        # /feedback + /feedback/summary
        feedback = self.api.root.add_resource("feedback")
        add_route(feedback, "POST", self.feedback_fn)
        feedback_summary = feedback.add_resource("summary")
        add_route(feedback_summary, "GET", self.feedback_fn)

        # /evaluate
        evaluate = self.api.root.add_resource("evaluate")
        add_route(evaluate, "POST", self.evaluation_fn)

        # /admin/*
        admin = self.api.root.add_resource("admin")
        admin_metrics = admin.add_resource("metrics")
        add_route(admin_metrics, "GET", self.admin_fn)

        admin_audit = admin.add_resource("audit")
        add_route(admin_audit, "GET", self.admin_fn)
        admin_audit_verify = admin_audit.add_resource("verify")
        add_route(admin_audit_verify, "GET", self.admin_fn)

        admin_documents = admin.add_resource("documents")
        add_route(admin_documents, "GET", self.admin_fn)

        admin_config = admin.add_resource("config")
        add_route(admin_config, "GET", self.admin_fn)

    # ==================================================================
    # S3 -> document processor
    # ==================================================================
    def _wire_bucket_events(self) -> None:
        from aws_cdk import aws_s3_notifications as s3n

        self.doc_bucket.add_event_notification(
            s3.EventType.OBJECT_CREATED,
            s3n.LambdaDestination(self.documents_fn),
            s3.NotificationKeyFilter(prefix="documents/"),
        )

    # ==================================================================
    # Monitoring
    # ==================================================================
    def _create_monitoring(self) -> None:
        ns = self.metrics_namespace
        dims = {"Stage": self.stage_name}

        def custom(metric_name: str, statistic: str = "Sum", period_seconds: int = 300) -> cloudwatch.Metric:
            return cloudwatch.Metric(
                namespace=ns,
                metric_name=metric_name,
                dimensions_map=dims,
                statistic=statistic,
                period=Duration.seconds(period_seconds),
            )

        self.alert_topic = sns.Topic(self, "AlertTopic", topic_name=f"{self.prefix}-alerts")
        alert_email = self.node.try_get_context("alertEmail")
        if alert_email:
            self.alert_topic.add_subscription(sns_subscriptions.EmailSubscription(str(alert_email)))

        def alarm(construct_id: str, metric: cloudwatch.IMetric, threshold: float, *, description: str, periods: int = 2) -> cloudwatch.Alarm:
            created = cloudwatch.Alarm(
                self,
                construct_id,
                metric=metric,
                threshold=threshold,
                evaluation_periods=periods,
                datapoints_to_alarm=periods,
                comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
                treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
                alarm_description=description,
            )
            created.add_alarm_action(cw_actions.SnsAction(self.alert_topic))
            self.alarms[construct_id] = created
            return created

        self.alarms: dict[str, cloudwatch.Alarm] = {}

        # Error rate on the query path (Lambda errors + throttles).
        alarm(
            "QueryErrorAlarm",
            self.query_fn.metric_errors(period=Duration.minutes(5)),
            threshold=3,
            description="Query Lambda is returning errors",
        )
        alarm(
            "StreamErrorAlarm",
            self.stream_fn.metric_errors(period=Duration.minutes(5)),
            threshold=3,
            description="Streaming query Lambda is returning errors",
        )
        alarm(
            "IngestErrorAlarm",
            self.documents_fn.metric_errors(period=Duration.minutes(15)),
            threshold=1,
            periods=1,
            description="Document ingestion failed",
        )
        alarm(
            "QueryLatencyP95Alarm",
            custom("LatencyMs", "p95"),
            threshold=float(self.node.try_get_context("latencyAlarmMs") or 12000),
            description="p95 end-to-end query latency exceeded the SLO",
        )
        alarm(
            "DailyCostAlarm",
            custom("CostUsd", "Sum", 86400),
            threshold=float(self.node.try_get_context("dailyCostAlarmUsd") or 10.0),
            periods=1,
            description="Estimated model spend in the last 24h exceeded the budget",
        )
        alarm(
            "GuardrailBlockSpikeAlarm",
            custom("Blocked", "Sum"),
            threshold=float(self.node.try_get_context("blockedAlarmCount") or 20),
            periods=1,
            description="Unusual volume of guardrail blocks - possible abuse or a misbehaving client",
        )

        self.dashboard = cloudwatch.Dashboard(
            self,
            "AssistantDashboard",
            dashboard_name=f"{self.prefix}-overview",
            default_interval=Duration.hours(3),
        )

        self.dashboard.add_widgets(
            cloudwatch.TextWidget(
                markdown=(
                    f"# Enterprise GenAI Knowledge Assistant ({self.stage_name})\n"
                    f"Metrics namespace `{ns}` - API `{self.api.url}` - alerts on `{self.alert_topic.topic_name}`"
                ),
                width=24,
                height=2,
            )
        )
        self.dashboard.add_widgets(
            cloudwatch.SingleValueWidget(
                title="Queries",
                metrics=[custom("QueryCount", "Sum", 3600)],
                width=4,
                height=4,
                period=Duration.hours(1),
            ),
            cloudwatch.SingleValueWidget(
                title="Estimated spend (USD)",
                metrics=[custom("CostUsd", "Sum", 3600)],
                width=4,
                height=4,
                period=Duration.hours(1),
            ),
            cloudwatch.SingleValueWidget(
                title="p95 latency (ms)",
                metrics=[custom("LatencyMs", "p95", 3600)],
                width=4,
                height=4,
                period=Duration.hours(1),
            ),
            cloudwatch.SingleValueWidget(
                title="Cache hit rate",
                metrics=[custom("CacheHit", "Average", 3600)],
                width=4,
                height=4,
                period=Duration.hours(1),
            ),
            cloudwatch.SingleValueWidget(
                title="Guardrail blocks",
                metrics=[custom("Blocked", "Sum", 3600)],
                width=4,
                height=4,
                period=Duration.hours(1),
            ),
            cloudwatch.SingleValueWidget(
                title="Fallback model calls",
                metrics=[custom("FallbackUsed", "Sum", 3600)],
                width=4,
                height=4,
                period=Duration.hours(1),
            ),
        )

        self.dashboard.add_widgets(
            cloudwatch.GraphWidget(
                title="Query volume and cost",
                left=[custom("QueryCount", "Sum", 3600)],
                right=[custom("CostUsd", "Sum", 3600)],
                width=12,
                height=6,
                period=Duration.hours(1),
            ),
            cloudwatch.GraphWidget(
                title="Latency (ms)",
                left=[custom("LatencyMs", "p50", 300), custom("LatencyMs", "p95", 300)],
                right=[custom("RetrievalLatencyMs", "Average", 300)],
                width=12,
                height=6,
                period=Duration.minutes(5),
            ),
        )

        self.dashboard.add_widgets(
            cloudwatch.GraphWidget(
                title="Tokens and routing",
                left=[custom("InputTokens", "Sum", 3600), custom("OutputTokens", "Sum", 3600)],
                right=[custom("FallbackUsed", "Sum", 3600), custom("CacheHit", "Sum", 3600)],
                width=12,
                height=6,
                period=Duration.hours(1),
            ),
            cloudwatch.GraphWidget(
                title="Lambda errors and duration",
                left=[self.query_fn.metric_errors(period=Duration.minutes(5)), self.stream_fn.metric_errors(period=Duration.minutes(5))],
                right=[self.query_fn.metric_duration(period=Duration.minutes(5))],
                width=12,
                height=6,
                period=Duration.minutes(5),
            ),
        )

        self.dashboard.add_widgets(
            cloudwatch.LogQueryWidget(
                title="Recent query events",
                log_group_names=[self.query_fn.log_group.log_group_name],
                query_lines=[
                    "fields @timestamp, event, tier, model_id, latency_ms, cost_usd, cache_hit, blocked",
                    'filter event in ["query.completed", "query.failed", "safety.blocked", "routing.fallback"]',
                    "sort @timestamp desc",
                    "limit 30",
                ],
                width=12,
                height=7,
            ),
            cloudwatch.LogQueryWidget(
                title="Guardrail & injection signals",
                log_group_names=[self.query_fn.log_group.log_group_name, self.stream_fn.log_group.log_group_name],
                query_lines=[
                    "fields @timestamp, event, signal, reason, request_id",
                    'filter event like /guardrail|injection|safety/',
                    "sort @timestamp desc",
                    "limit 30",
                ],
                width=12,
                height=7,
            ),
        )
        self.dashboard.add_widgets(
            cloudwatch.AlarmStatusWidget(
                title="Alarms",
                alarms=list(self.alarms.values()),
                width=24,
                height=4,
            )
        )

    # ==================================================================
    # Frontend deployment
    # ==================================================================
    def _deploy_frontend(self) -> None:
        built = os.path.join(ROOT, "frontend", "dist")
        placeholder = os.path.join(ROOT, "frontend", "placeholder")
        source_dir = built if os.path.isdir(built) and os.listdir(built) else placeholder

        s3deploy.BucketDeployment(
            self,
            "FrontendDeployment",
            sources=[s3deploy.Source.asset(source_dir)],
            destination_bucket=self.site_bucket,
            distribution=self.distribution,
            distribution_paths=["/*"],
            prune=True,
        )

    # ==================================================================
    # Outputs
    # ==================================================================
    def _create_outputs(self) -> None:
        outputs = {
            "ApiUrl": self.api.url,
            "StreamUrl": self.stream_url,
            "UserPoolId": self.user_pool.user_pool_id,
            "UserPoolClientId": self.user_pool_client.user_pool_client_id,
            "UserPoolDomain": self.user_pool_domain.domain_name,
            "FrontendUrl": self.frontend_url,
            "DashboardName": self.dashboard.dashboard_name,
            "DocumentBucketName": self.doc_bucket.bucket_name,
            "AlertTopicArn": self.alert_topic.topic_arn,
            "MetricsNamespace": self.metrics_namespace,
            "GuardrailId": self.guardrail_id,
        }
        for key, value in outputs.items():
            CfnOutput(self, f"Out{key}", key=key, value=value, export_name=f"{self.prefix}-{key}")
