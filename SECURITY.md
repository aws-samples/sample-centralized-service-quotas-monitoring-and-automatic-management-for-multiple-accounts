# Security

## Reporting a vulnerability

If you discover a potential security issue in this project, notify AWS/Amazon Security through the [vulnerability reporting page](https://aws.amazon.com/security/vulnerability-reporting/). Please do **not** create a public GitHub issue.

## Scope of this sample

This repository is sample code, for non-production usage. Before you deploy it, work with your security and legal teams to meet your organizational security, regulatory, and compliance requirements.

The security model of the sample (least-privilege customer role with an ExternalId, private networking, Amazon Cognito sign-in with admin and read-only groups, encryption at rest, and secrets in AWS Secrets Manager) is described in the [Security section of the README](README.md#security) and in [docs/permissions.md](docs/permissions.md).
