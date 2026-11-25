# Security scanner notes

This page lists the findings that static scanners still report for this
repository, and every inline annotation that suppresses a finding. Each row
gives the reason and what to change if the finding matters in your
environment. The scanners and rule sets are:

- checkov 3.4.5 on `deploy/cloudformation` (the CI run uses
  `.checkov.yaml` and honours the inline `Metadata.checkov` skips; the rows
  below are what checkov reports when those skips are ignored);
- cfn-guard with every rule family of the AWS Guard Rules Registry, with
  the template `Metadata.guard` suppressions ignored;
- semgrep with `r/javascript.browser.security`, `r/python.lang.security`,
  `r/python.sh`, `r/python.flask.security` and `p/python`, tests included,
  with `--disable-nosem`;
- bandit on `dashboard` and `deploy`, tests included, with `--ignore-nosec`;
- trivy (`config`);
- pip-audit on the three `requirements*.txt` files (no known
  vulnerabilities).

Line numbers refer to the files at the time of writing.

## Remaining HIGH findings

None. checkov with the inline skips ignored reports no HIGH rule; semgrep
reports no ERROR. The three TLS findings of the CloudFront release
(CKV_AWS_2 and CKV_AWS_103 on the internal ALB's HTTP listener, CKV_AWS_174
on the CloudFront default certificate) are gone with those resources: the
dashboard's only entry point is the API Gateway default endpoint with the
security policy `SecurityPolicy_TLS13_1_2_2021_06` (TLS 1.3 and 1.2 only).
CKV_AWS_59 (API methods without authorization) is fixed by the REQUEST
Lambda authorizer on both methods.

Measured on this commit with skips disabled: checkov 218 passed, 6 failed
(the CKV_AWS_116, 117, 120 and 173 rows below); semgrep 13 results, 0 ERROR;
pip-audit 0 vulnerabilities.

## Other CloudFormation findings

These findings are below HIGH in checkov and cfn-guard, or come only from
the local trivy run (which rates some of them HIGH). Each one remains by
design or is a false positive, as its row explains.

| Scanner | Rule | Resource (file:line) | Why it remains | How to remediate |
|---|---|---|---|---|
| checkov | CKV_AWS_116 (Lambda dead-letter queue) | `QuotaWardenQuotaCollector` (`05-lambda-quota-collector.yaml:492`) | The function is invoked by an SQS event source mapping. Failed messages go to the queue's own dead-letter queue (`<StackName>-QuotaCollectionDLQ`); a function DLQ applies only to asynchronous invocations. | None needed. |
| checkov, cfn-guard | CKV_AWS_116, LAMBDA_DLQ_CHECK (Lambda dead-letter queue) | `WebFunction`, `WebAuthorizerFunction` (`04-service.yaml:515`, `:659`) | API Gateway invokes both functions synchronously; the client gets the error. A function DLQ applies only to asynchronous invocations. | None needed. |
| checkov, cfn-guard, trivy | CKV_AWS_120, API_GW_CACHE_ENABLED_AND_ENCRYPTED, AWS-0190 (API Gateway caching) | `ApiStage` (`04-service.yaml:837`) | The methods stream their responses (`ResponseTransferMode: STREAM`), which API Gateway caching does not support, and every response is per user and must not be cached. | None needed. |
| cfn-guard | LAMBDA_INSIDE_VPC, LAMBDA_CONCURRENCY_CHECK, CW_LOGGROUP_RETENTION_PERIOD_CHECK | `04-service.yaml`, `05-lambda-quota-collector.yaml` | The rules can't evaluate `!If` and `!Ref` values. The web function and the authorizer join the private subnets when they exist (`WebInVpc`), both set `ReservedConcurrentExecutions` from a parameter, and every log group sets `RetentionInDays: !Ref LogRetentionDays`. The collector is outside the VPC (next row). | None needed. |
| checkov | CKV_AWS_117 (Lambda in a VPC) | `QuotaWardenQuotaCollector` (`05-lambda-quota-collector.yaml:492`) | The collector has no inbound path and calls only AWS APIs (STS into the monitored accounts, Service Quotas, CloudWatch, DynamoDB, SQS) in many Regions. Running it outside a VPC avoids a NAT dependency for the cross-Region calls. Access is controlled by IAM. | Add `VpcConfig` with private subnets that have NAT or the needed VPC endpoints in every monitored Region. |
| checkov | CKV_AWS_173 (Lambda environment variables encrypted with a customer managed key) | `QuotaWardenQuotaCollector` (`05-lambda-quota-collector.yaml:492`) | The environment holds only names and settings (table names, queue URL, Region list), no secrets. Lambda encrypts it at rest with an AWS managed key. | Add `KmsKeyArn` to the function with the data key, and grant the collector role `kms:Decrypt` on it. |
| cfn-guard | S3_BUCKET_DEFAULT_LOCK_ENABLED | `ArtifactsBucket`, `AccessLogsBucket` (`08-artifacts.yaml`) | Object Lock would prevent the access-log expiry and the artifact cleanup that `destroy.sh --purge` performs. | Enable Object Lock on new buckets if your retention policy requires it. |
| cfn-guard | S3_BUCKET_NO_PUBLIC_RW_ACL | `ArtifactsBucket`, `AccessLogsBucket` (`08-artifacts.yaml`) | The rule expects an explicit `AccessControl` value. Both buckets have all four Block Public Access settings on, so a public ACL is rejected. | None needed. |
| cfn-guard | S3_BUCKET_REPLICATION_ENABLED | `ArtifactsBucket`, `AccessLogsBucket` (`08-artifacts.yaml`) | Single-Region sample. The artifacts are rebuilt by `deploy.sh`, and access logs are kept for `AccessLogRetentionDays`. | Add a replication configuration to a bucket in another Region. |
| trivy | AWS-0035 (EFS in-transit encryption) | `SchedulerTaskDefinition` (`04-service.yaml:938`) | False positive: the task definition has no EFS volume. The only volume is the task-local `/tmp`. | None needed. |
| trivy | AWS-0096 x2 (SQS queue not encrypted) | `QuotaWardenQuotaCollectionDLQ`, `QuotaWardenQuotaCollection` (`05-lambda-quota-collector.yaml:200`, `:212`) | False positive: both queues set `KmsMasterKeyId: !Ref KmsKeyArn`. `KmsKeyArn` is a required parameter without a default, and trivy reads an empty value for it. `deploy.sh` always passes the data key. | None needed. |
| trivy | AWS-0132 (S3 encryption with a customer managed key) | `ArtifactsBucket` (`08-artifacts.yaml:31`) | False positive, same cause as AWS-0096: the bucket uses SSE-KMS with `!Ref KmsKeyArn`. | None needed. |
| checkov (inline skip), trivy | CKV_AWS_145, AWS-0132 (S3 encryption with KMS) | `AccessLogsBucket` (`08-artifacts.yaml:99`) | The bucket receives S3 server access logs, and S3 server access logging supports only SSE-S3 default encryption on the destination bucket. | None needed. |
| trivy | AWS-0164 x2 (subnet assigns public IPs) | `PublicSubnet1`, `PublicSubnet2` (`01-networking.yaml:145`, `:159`) | The public subnets hold the NAT gateway and, with `UsePrivateSubnets=false`, the scheduler task. Nothing in them accepts inbound traffic from the internet ([architecture.md](architecture.md#exposure-model)). | Keep `UsePrivateSubnets=true` (default). |

## Code annotations

Each annotation sits on one line and carries its reason in the code.

| Scanner | Rule | File:line | Why it is suppressed | How to remediate |
|---|---|---|---|---|
| semgrep | `csv-writer-injection` (`nosemgrep`) | `dashboard/app/api/quotawarden.py:790` | Every CSV export goes through this writer, which neutralizes cells that start with `=`, `+`, `-`, `@`, tab or carriage return before writing. | None needed. |
| bandit | B105, B106 (`nosec`) | Test fixtures in `dashboard/tests` (for example `fixtures_scale.py:26`, `unit/test_session_store.py:28`, `load/real_read_api.py:52`) | Fake values for tests, not credentials. Each line says `test fixture, not a credential`. | None needed. |
| bandit | B105 (`nosec`) | `dashboard/app/services/fake_aws.py:165`, `:352` and the copies in `deploy/lambda/quota_collector/fake_aws.py` | Pagination key names (`NextToken`, `nextToken`), not secrets. | None needed. |
| bandit | B108 (`nosec`) | `deploy/gunicorn.conf.py:32`, `dashboard/tests/unit/test_image_and_requirements.py:113` | gunicorn writes its worker heartbeat files to tmpfs (`/dev/shm`, or `/tmp` on Lambda through `GUNICORN_WORKER_TMP_DIR`) because the root filesystem is read-only. The test asserts the default. | None needed. |
| bandit | B310 (`nosec`) | `dashboard/app/clients/jira_client.py:293`, `dashboard/app/services/unhappy_path_processor.py:112` | The URL passes through a check that allows only `https://` URLs. | None needed. |
| checkov | CKV_AWS_145 (inline skip) | `AccessLogsBucket` (`08-artifacts.yaml`) | See the CloudFormation table. | See the CloudFormation table. |
| checkov | CKV_AWS_116, CKV_AWS_120 (inline skip) | `04-service.yaml` | See the CloudFormation table. | See the CloudFormation table. |

## Fixed findings

These findings were removed by changing the code, not by suppressing them.

| Scanner | Rule | Resource or file | Fix |
|---|---|---|---|
| checkov, cfn-guard | CKV_AWS_18, S3_BUCKET_LOGGING_ENABLED (S3 bucket has access logging) | `AccessLogsBucket` (`08-artifacts.yaml:100`) | The log bucket logs into its own prefix (`s3/access-logs/`) so every bucket has access logging, and this causes a small extra stream of log records that expire with `AccessLogRetentionDays`. The bucket policy lets `logging.s3.amazonaws.com` write only under that prefix, with `aws:SourceArn` set to the bucket and an `aws:SourceAccount` condition. |
| checkov, trivy | CKV_AWS_2, CKV_AWS_103, CKV_AWS_174, AWS-0054 (TLS on the ALB listener and CloudFront) | `04-service.yaml` | The internal ALB, its HTTP listener and the CloudFront distribution were replaced by API Gateway with the TLS 1.3/1.2 security policy and `STRICT` endpoint access. |
| checkov | CKV_AWS_59 (API Gateway method without authorization) | `ApiRootMethod`, `ApiProxyMethod` (`04-service.yaml:763`, `:778`) | Both methods use the REQUEST Lambda authorizer (`AuthorizationType: CUSTOM`). |
| checkov | CKV_AWS_115, CKV_AWS_173 (Lambda concurrency, environment encryption) | `WebFunction`, `WebAuthorizerFunction` | Both functions set `ReservedConcurrentExecutions` and encrypt their environment with the data key. |
| bandit | B506 (`yaml.load`) | `dashboard/tests/unit/cfn_yaml.py` | The test helper constructs the `SafeLoader` subclass and calls `get_single_data()` instead of `yaml.load`. |
| semgrep, bandit | `dangerous-subprocess-use-audit`, B603 | `dashboard/tests/unit/proc.py` and its callers | The wrapper was removed. Tests that run a shell script call `subprocess` with a literal `bash` first argv element and a script file, never `bash -c` with a built string. Tests of Python entry points call the module's `main(argv)` in process. |
| semgrep | `insecure-innerhtml`, `insecure-document-method` | `dashboard/app/static/qw_components.js` | The `innerHTML` sink was removed. The templating helper builds DOM nodes, and `DOMParser` parses only the literal template strings, never interpolated values. |

## Lower-severity semgrep findings

These are reported as WARNING or INFO and are not suppressed.

| Rule | File:line | Assessment |
|---|---|---|
| `python-logger-credential-disclosure` x4 | `dashboard/app/api/cognito_auth.py:218`, `:225`, `:228`, `:316` | The messages log the token type, the verification error class or the HTTP status. No token value is logged. |
| `make-response-with-unknown-content` x3 | `dashboard/app/api/cognito_auth.py:365`, `:471`, `:482` | The responses are fixed strings or a JSON body built with `jsonify`. |
| `regex_dos` x3 | `dashboard/app/api/guards.py:27`, `dashboard/app/direct_role_mapping.py:71`, `deploy/lambda/quota_collector/direct_role_mapping.py:71` | Anchored patterns that validate Region names and role ARNs. Reviewed, not changed. |
| `dynamic-urllib-use-detected` x2 | `dashboard/app/clients/jira_client.py:293`, `dashboard/app/services/unhappy_path_processor.py:112` | Same lines as the B310 annotations: only `https://` URLs are allowed. |
| `use-defusedcsv` | `dashboard/app/api/quotawarden.py:787` | The formula-safe CSV writer above handles the case this rule targets. |
