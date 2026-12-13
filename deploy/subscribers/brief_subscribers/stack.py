"""BriefSubscribersStack — the public subscribe/confirm/unsubscribe surface.

See docs/adr/0001-serverless-subscription-architecture.md for the architecture this
implements: S3 + CloudFront (static site) -> API Gateway HTTP API -> three Lambdas ->
DynamoDB -> SES. See docs/adr/0002 for the IAM design and docs/adr/0003 for the data
model. This module is built incrementally (table + Lambda roles first, then the API,
then the static site) to match the developer task's staged commit plan; each stage is
additive to the previous one.
"""

from pathlib import Path

import aws_cdk as cdk
from aws_cdk import (
    Duration,
    RemovalPolicy,
    Stack,
    aws_apigatewayv2 as apigwv2,
    aws_apigatewayv2_integrations as apigwv2_integrations,
    aws_certificatemanager as acm,
    aws_cloudfront as cloudfront,
    aws_cloudfront_origins as origins,
    aws_dynamodb as dynamodb,
    aws_iam as iam,
    aws_lambda as _lambda,
    aws_s3 as s3,
    aws_s3_deployment as s3_deployment,
)
from constructs import Construct

FUNCTIONS_DIR = Path(__file__).resolve().parent.parent / "functions"
LAYERS_DIR = Path(__file__).resolve().parent.parent / "layers"
SITE_DIR = Path(__file__).resolve().parent.parent / "site"

SUBSCRIBER_SENDER = "aibriefing@mschweier.com"

# The pre-existing Polly/S3/SES bucket (deploy/iam-policy.json, deploy/managed-agent's
# PIPELINE_BUCKET_NAME) -- NOT managed by this CDK app, but the welcome-send Lambda
# below needs a scoped read grant on it (PRD docs/prd/instant-welcome-brief.md FR-14,
# same-account cross-stack S3 grant per that PRD's constraints section).
PIPELINE_BUCKET_NAME = "cowork-polly-tts-740353583786"

# Fallback CORS origin used only when no `subscribeDomainName` context is supplied (e.g.
# a bare `cdk synth` before DNS is decided). Real deploys should pass
# `-c subscribeDomainName=briefing.mschweier.com` (or set it in cdk.json context) so CORS
# is locked to the actual site origin, per the developer task and ADR-0001.
DEFAULT_SUBSCRIBE_DOMAIN = "briefing.mschweier.com"


class BriefSubscribersStack(Stack):
    """One stack: DynamoDB, three Lambdas + roles, HTTP API, static site."""

    def __init__(self, scope: Construct, construct_id: str, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)

        self.subscribe_domain_name = self.node.try_get_context("subscribeDomainName")
        self.certificate_arn = self.node.try_get_context("certificateArn")
        # Optional, backward-compatible: the deploy/feedback/ stack's token-signing
        # secret ARN, supplied only once that stack has been deployed and output it
        # (docs/prd/reader-feedback.md, ADR-0011/ADR-0012 §B). Absent by default so this
        # stack keeps synthesizing/deploying cleanly before the feedback stack exists or
        # before this context is supplied -- no grant, no env var, when unset (see
        # _build_welcome_send_function() below).
        self.feedback_token_secret_arn = self.node.try_get_context("feedbackTokenSecretArn")
        # The feedback site's base URL for the embedded link. Per ADR-0012 §B "DNS
        # sequencing", this deliberately does NOT default to the live
        # https://feedback.mschweier.com host -- it must point at whatever host is
        # actually validated at deploy time (the feedback stack's CloudFront default
        # domain during phases 1-3, the custom domain only after the human completes
        # DNS cutover, PRD §8 phase 4). No fallback here: if unset while
        # feedbackTokenSecretArn IS set, the welcome-send Lambda's FEEDBACK_BASE_URL env
        # var is simply not set, and the handler's own fail-safe skips the link (never
        # blocks the send) -- see deploy/feedback/README.md's wiring section.
        self.feedback_base_url = self.node.try_get_context("feedbackBaseUrl")

        # Hibernation switch (docs/adr/0019 D1/D3): a CloudFormation PARAMETER, so the
        # state is auditable with `describe-stacks` and flipping it is an
        # `update-stack --use-previous-template` that builds no asset. Default "false"
        # == today's live state, so introducing it is a no-op deployment. It reaches
        # ONLY the subscribe Lambda (below) -- confirm, unsubscribe and the feedback
        # form keep working unchanged in both states (PRD suspend-resume.md FR-6/AC-7).
        self.signups_paused_param = cdk.CfnParameter(
            self,
            "SignupsPaused",
            type="String",
            allowed_values=["true", "false"],
            default="false",
            description=(
                "Whether POST /subscribe answers 503 with a 'currently paused' page instead of "
                "signing anyone up (ADR-0019). Confirm, unsubscribe and feedback are unaffected."
            ),
        )

        self.table = self._build_table()
        self.common_layer = self._build_common_layer()

        self.subscribe_fn = self._build_subscribe_function()
        # Built before confirm_fn: confirm's role/env need this function's ARN
        # (docs/adr/0009). Not given an HTTP API route -- it's invoked only
        # asynchronously by confirm_fn, never called directly by a client.
        self.welcome_send_fn = self._build_welcome_send_function()
        self.confirm_fn = self._build_confirm_function(self.welcome_send_fn)
        self.unsubscribe_fn = self._build_unsubscribe_function()

        self.http_api = self._build_http_api()

        # The subscribe Lambda builds the confirm link it emails out, so it needs its own
        # API's base URL. Wired here (not at function-creation time) because the HTTP API
        # doesn't exist yet when _build_subscribe_function() runs — CloudFormation resolves
        # this Fn::GetAtt reference fine since it's just string interpolation into an env
        # var, not a runtime call cycle. Without this, confirm_link falls back to a relative
        # path and mail clients mangle it (e.g. macOS Mail turns it into an unclickable
        # x-webdoc:// URL).
        self.subscribe_fn.add_environment("API_BASE_URL", self.http_api.api_endpoint)
        # Same reasoning for the welcome-send Lambda's unsubscribe-link base URL.
        self.welcome_send_fn.add_environment("SUBSCRIBERS_API_BASE_URL", self.http_api.api_endpoint)

        self.site_bucket, self.distribution = self._build_static_site()

        cdk.CfnOutput(self, "SubscribersTableName", value=self.table.table_name)
        cdk.CfnOutput(self, "SubscribersTableArn", value=self.table.table_arn)
        cdk.CfnOutput(
            self,
            "SubscribersStatusIndexArn",
            value=f"{self.table.table_arn}/index/status-index",
            description="Use this exact ARN in deploy/iam-policy.json's DynamoDBSubscribersQuery Sid (ADR-0002).",
        )

    # ------------------------------------------------------------------
    # Data
    # ------------------------------------------------------------------
    def _build_table(self) -> dynamodb.Table:
        """DynamoDB table `brief-subscribers` per docs/adr/0003.

        PK `email` (normalized lowercase); GSI `status-index` on `status` for the
        fan-out's Query-only read; TTL on `confirmTokenExpiresAt` to auto-purge
        never-confirmed rows ~48h after creation.
        """
        table = dynamodb.Table(
            self,
            "SubscribersTable",
            table_name="brief-subscribers",
            partition_key=dynamodb.Attribute(name="email", type=dynamodb.AttributeType.STRING),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            time_to_live_attribute="confirmTokenExpiresAt",
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(
                point_in_time_recovery_enabled=True
            ),
            removal_policy=RemovalPolicy.RETAIN,
            # RETAIN already stops CloudFormation from deleting the table with the stack;
            # deletion protection also stops a direct `aws dynamodb delete-table` or a
            # console click (ADR-0019: this data has to survive an open-ended hibernation,
            # and the subscriber rows are the one thing here that cannot be regenerated).
            # Set on the EXISTING table in place — DeletionProtectionEnabled is an
            # updatable property, so this is not a replacement (confirm on `cdk diff`:
            # the table must show as [~] with only that property added).
            deletion_protection=True,
        )
        table.add_global_secondary_index(
            index_name="status-index",
            partition_key=dynamodb.Attribute(name="status", type=dynamodb.AttributeType.STRING),
            projection_type=dynamodb.ProjectionType.INCLUDE,
            non_key_attributes=["firstName", "unsubscribeToken"],
        )
        return table

    def _build_common_layer(self) -> _lambda.LayerVersion:
        return _lambda.LayerVersion(
            self,
            "SubscriberCommonLayer",
            code=_lambda.Code.from_asset(str(LAYERS_DIR / "common"), exclude=["__pycache__", "*.pyc"]),
            compatible_runtimes=[_lambda.Runtime.PYTHON_3_13],
            compatible_architectures=[_lambda.Architecture.ARM_64],
            description="Shared email-normalization/token/DynamoDB helpers for the subscriber Lambdas.",
        )

    # ------------------------------------------------------------------
    # Compute — one function-scoped least-privilege role per Lambda (ADR-0002 §A)
    # ------------------------------------------------------------------
    def _base_function_kwargs(
        self, handler_dir: str, *, timeout: Duration = Duration.seconds(10), memory_size: int = 128
    ) -> dict:
        """Shared Lambda construction kwargs. `timeout`/`memory_size` default to the
        three original (DynamoDB-only, sub-second) functions' sizing; the welcome-send
        Lambda overrides both -- it reads the archived brief HTML from S3, resolves the
        audio object's metadata, and does an SES SendRawEmail: still a materially
        heavier unit of work than a DynamoDB row update (docs/adr/0009).

        NOTE: this docstring used to justify the override with "an S3 GetObject of a
        multi-MB MP3". That is no longer what happens -- since the audio-as-link feature
        (ADR-0017 D8) the MP3 is never downloaded at all; the Lambda only `HeadObject`s
        it for its lifecycle expiry. The override values are deliberately left UNCHANGED
        (they are now more generous than strictly needed) -- retuning them is a separate,
        owner-facing decision, not a drive-by edit on the branch that changed the email
        template."""
        return dict(
            runtime=_lambda.Runtime.PYTHON_3_13,
            architecture=_lambda.Architecture.ARM_64,
            handler="handler.handler",
            code=_lambda.Code.from_asset(str(FUNCTIONS_DIR / handler_dir), exclude=["__pycache__", "*.pyc"]),
            layers=[self.common_layer],
            timeout=timeout,
            memory_size=memory_size,
            environment={"SUBSCRIBERS_TABLE_NAME": self.table.table_name},
        )

    def _build_subscribe_function(self) -> _lambda.Function:
        role = iam.Role(
            self,
            "SubscribeFunctionRole",
            assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"),
            description="Least-privilege execution role for the subscribe Lambda (ADR-0002 A).",
        )
        role.add_managed_policy(
            iam.ManagedPolicy.from_aws_managed_policy_name("service-role/AWSLambdaBasicExecutionRole")
        )
        role.add_to_policy(
            iam.PolicyStatement(
                sid="SubscribersTableReadWrite",
                effect=iam.Effect.ALLOW,
                actions=["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem"],
                resources=[self.table.table_arn],
            )
        )
        role.add_to_policy(
            iam.PolicyStatement(
                sid="SesSendConfirmationFromAibriefing",
                effect=iam.Effect.ALLOW,
                actions=["ses:SendEmail", "ses:SendRawEmail"],
                # Resource must be "*", not just the sender's domain identity: when a
                # recipient address is itself a verified identity in this account (as SES
                # sandbox mode requires for every test recipient), SES's IAM check also
                # authorizes against that recipient identity's ARN, not only the sender's.
                # The FromAddress condition below remains the real security boundary — it
                # still restricts sending to exactly SUBSCRIBER_SENDER regardless of Resource.
                resources=["*"],
                conditions={"StringEquals": {"ses:FromAddress": SUBSCRIBER_SENDER}},
            )
        )
        fn = _lambda.Function(
            self,
            "SubscribeFunction",
            function_name="brief-subscribers-subscribe",
            role=role,
            **self._base_function_kwargs("subscribe"),
        )
        # The paused-state switch, wired to the parameter's Ref -- only this function
        # gets it (ADR-0019 D3). The handler's behaviour ships here, deployed and
        # dormant, which is what makes the later toggle a parameter-only update with no
        # asset build.
        fn.add_environment("SIGNUPS_PAUSED", self.signups_paused_param.value_as_string)
        return fn

    def _build_welcome_send_function(self) -> _lambda.Function:
        """The async-invoke target the confirm Lambda fires on a real pending->confirmed
        transition (docs/adr/0009). Holds the SES-send + scoped S3-read grants PRD
        instant-welcome-brief.md FR-13/FR-14 originally wrote against the confirm
        Lambda -- ADR-0009 moves them here deliberately, so the public-facing confirm
        Lambda never needs SES or S3 rights at all.
        """
        role = iam.Role(
            self,
            "WelcomeSendFunctionRole",
            assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"),
            description=(
                "Least-privilege execution role for the welcome-send Lambda "
                "(instant-welcome-brief.md FR-13/FR-14 as amended by ADR-0009: SES send "
                "+ scoped S3 read live here, not on the confirm Lambda)."
            ),
        )
        role.add_managed_policy(
            iam.ManagedPolicy.from_aws_managed_policy_name("service-role/AWSLambdaBasicExecutionRole")
        )
        role.add_to_policy(
            iam.PolicyStatement(
                sid="SesSendWelcomeFromAibriefing",
                effect=iam.Effect.ALLOW,
                actions=["ses:SendEmail", "ses:SendRawEmail"],
                # Resource "*" for the same reason as SubscribeFunctionRole's identical
                # grant above: a sandbox-verified recipient identity's ARN also needs
                # authorizing. ses:FromAddress remains the real boundary.
                resources=["*"],
                conditions={"StringEquals": {"ses:FromAddress": SUBSCRIBER_SENDER}},
            )
        )
        role.add_to_policy(
            iam.PolicyStatement(
                sid="S3ListBriefsPrefix",
                effect=iam.Effect.ALLOW,
                actions=["s3:ListBucket"],
                resources=[f"arn:{self.partition}:s3:::{PIPELINE_BUCKET_NAME}"],
                # Scoped to the `briefs/*` prefix only (FR-14) -- this Lambda has no
                # business listing anything else in the bucket (e.g. `audio/*` objects
                # are read directly by resolved key, never listed).
                conditions={"StringLike": {"s3:prefix": ["briefs/*"]}},
            )
        )
        role.add_to_policy(
            iam.PolicyStatement(
                sid="S3ReadBriefsAndAudio",
                effect=iam.Effect.ALLOW,
                actions=["s3:GetObject"],
                resources=[
                    f"arn:{self.partition}:s3:::{PIPELINE_BUCKET_NAME}/briefs/*",
                    f"arn:{self.partition}:s3:::{PIPELINE_BUCKET_NAME}/audio/*",
                ],
                # No write permission and no bucket-wide/account-wide grant (FR-14) --
                # exactly these two object prefixes, read-only.
            )
        )

        # Sid "ReadFeedbackTokenSecret" — optional, backward-compatible (PRD
        # docs/prd/reader-feedback.md, ADR-0011/ADR-0012 §B): only added when the
        # feedback stack's secret ARN has been supplied via the `feedbackTokenSecretArn`
        # context value (this app takes no build-time dependency on the feedback stack's
        # own synthesis, matching ADR-0012's "independent deploy lifecycles" decision --
        # the ARN is a plain string, not a CDK cross-stack import). Scoped to exactly
        # that one secret ARN, same shape as the managed-agent stack's identical grant.
        feedback_env = {}
        if self.feedback_token_secret_arn:
            role.add_to_policy(
                iam.PolicyStatement(
                    sid="ReadFeedbackTokenSecret",
                    effect=iam.Effect.ALLOW,
                    actions=["secretsmanager:GetSecretValue"],
                    resources=[self.feedback_token_secret_arn],
                )
            )
            feedback_env["FEEDBACK_TOKEN_SECRET_ARN"] = self.feedback_token_secret_arn
            if self.feedback_base_url:
                feedback_env["FEEDBACK_BASE_URL"] = self.feedback_base_url

        fn = _lambda.Function(
            self,
            "WelcomeSendFunction",
            function_name="brief-subscribers-welcome-send",
            role=role,
            **self._base_function_kwargs("welcome-send", timeout=Duration.seconds(60), memory_size=512),
        )
        for key, value in feedback_env.items():
            fn.add_environment(key, value)
        return fn

    def _build_confirm_function(self, welcome_send_fn: _lambda.Function) -> _lambda.Function:
        role = iam.Role(
            self,
            "ConfirmFunctionRole",
            assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"),
            description="Least-privilege execution role for the confirm Lambda (ADR-0002 A).",
        )
        role.add_managed_policy(
            iam.ManagedPolicy.from_aws_managed_policy_name("service-role/AWSLambdaBasicExecutionRole")
        )
        role.add_to_policy(
            iam.PolicyStatement(
                sid="SubscribersTableReadUpdate",
                effect=iam.Effect.ALLOW,
                actions=["dynamodb:GetItem", "dynamodb:UpdateItem"],
                resources=[self.table.table_arn],
            )
        )
        role.add_to_policy(
            iam.PolicyStatement(
                sid="InvokeWelcomeSendFunction",
                effect=iam.Effect.ALLOW,
                actions=["lambda:InvokeFunction"],
                # Scoped to this one target only -- no other SES/S3 rights land on this
                # role (ADR-0009's explicit deviation from FR-13/FR-14's literal wording).
                resources=[welcome_send_fn.function_arn],
            )
        )
        fn = _lambda.Function(
            self,
            "ConfirmFunction",
            function_name="brief-subscribers-confirm",
            role=role,
            **self._base_function_kwargs("confirm"),
        )
        fn.add_environment("WELCOME_FUNCTION_NAME", welcome_send_fn.function_arn)
        return fn

    def _build_unsubscribe_function(self) -> _lambda.Function:
        role = iam.Role(
            self,
            "UnsubscribeFunctionRole",
            assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"),
            description="Least-privilege execution role for the unsubscribe Lambda (ADR-0002 A).",
        )
        role.add_managed_policy(
            iam.ManagedPolicy.from_aws_managed_policy_name("service-role/AWSLambdaBasicExecutionRole")
        )
        role.add_to_policy(
            iam.PolicyStatement(
                sid="SubscribersTableReadUpdate",
                effect=iam.Effect.ALLOW,
                actions=["dynamodb:GetItem", "dynamodb:UpdateItem"],
                resources=[self.table.table_arn],
            )
        )
        fn = _lambda.Function(
            self,
            "UnsubscribeFunction",
            function_name="brief-subscribers-unsubscribe",
            role=role,
            **self._base_function_kwargs("unsubscribe"),
        )
        return fn

    # ------------------------------------------------------------------
    # API — HTTP API front door (ADR-0001): POST /subscribe, GET /confirm, GET /unsubscribe
    # ------------------------------------------------------------------
    def _build_http_api(self) -> apigwv2.HttpApi:
        allowed_origin = f"https://{self.subscribe_domain_name or DEFAULT_SUBSCRIBE_DOMAIN}"

        http_api = apigwv2.HttpApi(
            self,
            "SubscribersHttpApi",
            api_name="brief-subscribers-api",
            description="Public subscribe/confirm/unsubscribe front door for the daily AI brief.",
            cors_preflight=apigwv2.CorsPreflightOptions(
                allow_origins=[allowed_origin],
                allow_methods=[apigwv2.CorsHttpMethod.POST, apigwv2.CorsHttpMethod.GET],
                allow_headers=["Content-Type"],
                max_age=Duration.hours(1),
            ),
            create_default_stage=False,
        )

        # Explicit stage (not the "$default, auto-deployed" shortcut) so throttling is
        # configured deliberately rather than left at the HTTP API's own defaults.
        apigwv2.HttpStage(
            self,
            "SubscribersHttpApiStage",
            http_api=http_api,
            stage_name="$default",
            auto_deploy=True,
            throttle=apigwv2.ThrottleSettings(rate_limit=10, burst_limit=20),
        )

        http_api.add_routes(
            path="/subscribe",
            methods=[apigwv2.HttpMethod.POST],
            integration=apigwv2_integrations.HttpLambdaIntegration(
                "SubscribeIntegration", handler=self.subscribe_fn
            ),
        )
        http_api.add_routes(
            path="/confirm",
            methods=[apigwv2.HttpMethod.GET],
            integration=apigwv2_integrations.HttpLambdaIntegration(
                "ConfirmIntegration", handler=self.confirm_fn
            ),
        )
        http_api.add_routes(
            path="/unsubscribe",
            methods=[apigwv2.HttpMethod.GET],
            integration=apigwv2_integrations.HttpLambdaIntegration(
                "UnsubscribeIntegration", handler=self.unsubscribe_fn
            ),
        )

        cdk.CfnOutput(
            self,
            "HttpApiUrl",
            value=http_api.api_endpoint,
            description="Temporary execute-api base URL; wire the site's API_BASE_URL to this until custom-domain DNS is attached.",
        )
        return http_api

    # ------------------------------------------------------------------
    # Static site — private S3 bucket + CloudFront with Origin Access Control (ADR-0001)
    # ------------------------------------------------------------------
    def _build_static_site(self):
        bucket = s3.Bucket(
            self,
            "SubscribeSiteBucket",
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            encryption=s3.BucketEncryption.S3_MANAGED,
            enforce_ssl=True,
            removal_policy=RemovalPolicy.RETAIN,
        )

        # Custom domain + ACM cert are included here per ADR-0001, but actually attaching
        # DNS is a manual runbook step (deploy/subscribers/README.md) — this sandbox does
        # not have DNS access, so `certificateArn`/`subscribeDomainName` context values
        # are optional and the distribution falls back to its default *.cloudfront.net
        # domain when they are not supplied.
        certificate = None
        domain_names = None
        if self.certificate_arn and self.subscribe_domain_name:
            certificate = acm.Certificate.from_certificate_arn(
                self, "SubscribeSiteCertificate", self.certificate_arn
            )
            domain_names = [self.subscribe_domain_name]

        # The `/audio/*` behavior's own origin: the PRE-EXISTING, non-CDK-managed
        # pipeline bucket (ADR-0017 D2/D3/D7) -- a SEPARATE imported `Bucket.from_bucket_name`
        # reference from `PIPELINE_BUCKET_NAME` (not the site bucket above), read via Origin
        # Access Control. `addToResourcePolicy()` on an imported bucket is a silent no-op
        # (CDK's own aws_cloudfront_origins docs), so the bucket policy that actually grants
        # CloudFront read access is built explicitly below, AFTER the distribution exists
        # (it needs the distribution's id for the `AWS:SourceArn` condition).
        audio_bucket = s3.Bucket.from_bucket_name(self, "PipelineAudioBucket", PIPELINE_BUCKET_NAME)

        # Dedicated short-TTL cache policy (ADR-0017 D3) -- deliberately NOT
        # `CACHING_OPTIMIZED` (24h default / 1yr max), which could let an edge copy
        # outlive the deleted S3 object by up to a day. No cookies/query/header
        # forwarding (S3 needs nothing forwarded, and forwarding `Host` would break the
        # OAC SigV4 origin signature); `Accept-Encoding` cache-key dimensions disabled
        # (MP3 is already compressed, and this keeps range-GET handling simple).
        audio_cache_policy = cloudfront.CachePolicy(
            self,
            "AudioCachePolicy",
            comment="Short-TTL cache policy for /audio/* -- honest posture vs. the 7-day S3 lifecycle expiry (ADR-0017 D3).",
            min_ttl=Duration.seconds(0),
            default_ttl=Duration.hours(1),
            max_ttl=Duration.hours(24),
            cookie_behavior=cloudfront.CacheCookieBehavior.none(),
            query_string_behavior=cloudfront.CacheQueryStringBehavior.none(),
            header_behavior=cloudfront.CacheHeaderBehavior.none(),
            enable_accept_encoding_gzip=False,
            enable_accept_encoding_brotli=False,
        )

        # A friendly "Save as" filename (ADR-0017 D5) -- Polly's key begins with a dot, so
        # without this a saved file would be a hidden dotfile. `override=True` so this wins
        # over anything S3 itself sets. This is also the documented contingency slot for a
        # Content-Type override, unused here: phase-1 live verification (docs/notes/audio-link-phase1-evidence.md)
        # confirmed every sampled object already has ContentType audio/mpeg.
        audio_response_headers_policy = cloudfront.ResponseHeadersPolicy(
            self,
            "AudioResponseHeadersPolicy",
            comment="Friendly Content-Disposition filename for /audio/* (ADR-0017 D5).",
            custom_headers_behavior=cloudfront.ResponseCustomHeadersBehavior(
                custom_headers=[
                    cloudfront.ResponseCustomHeader(
                        header="Content-Disposition",
                        value='inline; filename="daily-ai-brief.mp3"',
                        override=True,
                    )
                ]
            ),
        )

        distribution = cloudfront.Distribution(
            self,
            "SubscribeSiteDistribution",
            default_root_object="index.html",
            domain_names=domain_names,
            certificate=certificate,
            default_behavior=cloudfront.BehaviorOptions(
                origin=origins.S3BucketOrigin.with_origin_access_control(bucket),
                viewer_protocol_policy=cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
                cache_policy=cloudfront.CachePolicy.CACHING_OPTIMIZED,
            ),
            # `/audio/*` -- the ONE new behavior this feature adds (ADR-0017 D3): GET/HEAD
            # only, no origin request policy (S3 needs nothing forwarded), no compression
            # (MP3 is already compressed). No `originPath` on the origin, so
            # `/audio/.<key>.mp3` maps to S3 key `audio/.<key>.mp3` verbatim.
            additional_behaviors={
                "/audio/*": cloudfront.BehaviorOptions(
                    origin=origins.S3BucketOrigin.with_origin_access_control(audio_bucket),
                    viewer_protocol_policy=cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
                    allowed_methods=cloudfront.AllowedMethods.ALLOW_GET_HEAD,
                    cached_methods=cloudfront.CachedMethods.CACHE_GET_HEAD,
                    cache_policy=audio_cache_policy,
                    response_headers_policy=audio_response_headers_policy,
                    compress=False,
                ),
            },
            error_responses=[
                # Unknown paths fall back to the subscribe page rather than S3's raw XML
                # 404/403 body (this is a small static site with no client-side router, so
                # there is no dedicated "not found" page to send them to instead).
                cloudfront.ErrorResponse(
                    http_status=404,
                    response_http_status=404,
                    response_page_path="/index.html",
                    ttl=Duration.minutes(5),
                ),
                cloudfront.ErrorResponse(
                    http_status=403,
                    response_http_status=404,
                    response_page_path="/index.html",
                    ttl=Duration.minutes(5),
                ),
            ],
        )

        # The bucket-policy statement that ACTUALLY grants CloudFront read access to
        # `audio/*` (ADR-0017 D2, owner-ratified at Gate 2, overriding the architect's
        # out-of-band recommendation). Built here, AFTER `distribution` exists, because the
        # `AWS:SourceArn` condition pins this ONE distribution -- the standard OAC
        # confused-deputy guard. There is no `distribution.distribution_arn` property, so
        # the ARN is built via `format_arn()`; reference direction is BucketPolicy ->
        # Distribution only (never the reverse, which would be a dependency cycle).
        #
        # STANDING OWNERSHIP RULE (ADR-0017 D2, non-negotiable): this stack is now the SOLE
        # owner of `cowork-polly-tts-740353583786`'s bucket-policy DOCUMENT. Every future
        # statement on this bucket MUST be added to this construct -- a statement applied
        # out-of-band via `aws s3api put-bucket-policy` will be SILENTLY CLOBBERED by the
        # next `cdk deploy` of this stack. See deploy/subscribers/README.md,
        # deploy/delivery/README.md, and deploy/managed-agent/README.md's out-of-band-steps
        # list for the same note. `RemovalPolicy.DESTROY` is set explicitly (it is CDK's
        # default for a `BucketPolicy`, but stated here so the choice is visible rather than
        # inherited) -- analysed as harmless in the ADR: no other consumer of this bucket
        # depends on the bucket policy (every other reader/writer uses identity-based IAM),
        # and destroying this stack also destroys the distribution the statement is pinned
        # to, so the grant would be dead either way.
        audio_bucket_policy = s3.BucketPolicy(
            self,
            "PipelineAudioBucketPolicy",
            bucket=audio_bucket,
            removal_policy=RemovalPolicy.DESTROY,
        )
        audio_bucket_policy.document.add_statements(
            iam.PolicyStatement(
                sid="AllowCloudFrontReadAudioPrefixOnly",
                effect=iam.Effect.ALLOW,
                principals=[iam.ServicePrincipal("cloudfront.amazonaws.com")],
                actions=["s3:GetObject"],
                # Ends in `/audio/*`, never `/*` -- `briefs/` (archived brief HTML/Markdown,
                # listening scripts, candidates, source-usage records) stays unreachable
                # through CloudFront (PRD R1, the single highest-consequence failure mode).
                resources=[f"arn:{self.partition}:s3:::{PIPELINE_BUCKET_NAME}/audio/*"],
                conditions={
                    "StringEquals": {
                        "AWS:SourceArn": self.format_arn(
                            service="cloudfront",
                            region="",
                            resource="distribution",
                            resource_name=distribution.distribution_id,
                        )
                    }
                },
            )
        )

        s3_deployment.BucketDeployment(
            self,
            "SubscribeSiteDeployment",
            sources=[s3_deployment.Source.asset(str(SITE_DIR))],
            destination_bucket=bucket,
            distribution=distribution,
            distribution_paths=["/*"],
        )

        cdk.CfnOutput(
            self,
            "SiteBucketName",
            value=bucket.bucket_name,
        )
        cdk.CfnOutput(
            self,
            "DistributionDomainName",
            value=distribution.distribution_domain_name,
            description="Reachable now at this *.cloudfront.net domain; briefing.mschweier.com requires the manual DNS step in deploy/subscribers/README.md.",
        )
        return bucket, distribution
