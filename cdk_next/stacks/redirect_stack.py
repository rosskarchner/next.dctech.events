"""NextRedirectStack — dctechevents.com and www.dctechevents.com -> https://dctech.events.

Adopted on 2026-12-04 from the old TypeScript app's `dctech-events-redirects`
stack with `cdk import` (run with CDK_IMPORT_MODE=1 so stack tags are left
off), so the properties below mirror what that stack had deployed. Two deliberate differences:

* No `auto_delete_objects`. That flag adds a Node.js custom-resource Lambda
  whose runtime then ages into deprecation notices; the bucket never holds
  objects (it only answers with a website redirect), so there is nothing to
  empty and the stack can be torn down without it.
* RETAIN on everything. These serve a live domain; deleting this stack by
  mistake should leave the redirect running.

A website-endpoint origin (not OAC) is required: only S3 *website* endpoints
honour RedirectAllRequestsTo, and they speak plain HTTP.
"""
import aws_cdk as cdk
import jsii
from aws_cdk import (
    aws_certificatemanager as acm,
    aws_cloudfront as cloudfront,
    aws_cloudfront_origins as origins,
    aws_route53 as route53,
    aws_s3 as s3,
)
from constructs import Construct

import config

# The fixed hosted-zone ID every CloudFront alias record points at.
CLOUDFRONT_ALIAS_ZONE_ID = "Z2FDTNDATAQYW2"


@jsii.implements(route53.IAliasRecordTarget)
class _CloudFrontAlias:
    """route53_targets.CloudFrontTarget, minus its CfnMapping.

    CloudFrontTarget looks the zone ID up through a Mappings section, and
    `cdk import` drops Mappings from the template it submits, so the import
    change set fails with "Mapping ... is not present". A literal avoids it.
    """

    def __init__(self, distribution: cloudfront.IDistribution) -> None:
        self._distribution = distribution

    def bind(self, _record, _zone=None) -> route53.AliasRecordTargetConfig:
        return route53.AliasRecordTargetConfig(
            dns_name=self._distribution.distribution_domain_name,
            hosted_zone_id=CLOUDFRONT_ALIAS_ZONE_ID,
        )


class NextRedirectStack(cdk.Stack):
    def __init__(self, scope: Construct, construct_id: str, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)

        zone = route53.HostedZone.from_hosted_zone_attributes(
            self,
            "RedirectZone",
            hosted_zone_id=config.REDIRECT_HOSTED_ZONE_ID,
            zone_name=config.REDIRECT_DOMAIN,
        )

        certificate = acm.Certificate(
            self,
            "RedirectCertificate",
            domain_name=config.REDIRECT_DOMAIN,
            subject_alternative_names=[f"www.{config.REDIRECT_DOMAIN}"],
            validation=acm.CertificateValidation.from_dns(zone),
        )
        certificate.apply_removal_policy(cdk.RemovalPolicy.RETAIN)

        bucket = s3.Bucket(
            self,
            "RedirectBucket",
            website_redirect=s3.RedirectTarget(
                host_name=config.DOMAIN,
                protocol=s3.RedirectProtocol.HTTPS,
            ),
            removal_policy=cdk.RemovalPolicy.RETAIN,
        )

        distribution = cloudfront.Distribution(
            self,
            "RedirectDistribution",
            comment=f"Redirect from {config.REDIRECT_DOMAIN} to {config.DOMAIN}",
            default_behavior=cloudfront.BehaviorOptions(
                origin=origins.S3StaticWebsiteOrigin(bucket),
                viewer_protocol_policy=cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
                compress=True,
                cache_policy=cloudfront.CachePolicy.CACHING_OPTIMIZED,
            ),
            domain_names=[config.REDIRECT_DOMAIN, f"www.{config.REDIRECT_DOMAIN}"],
            certificate=certificate,
            minimum_protocol_version=cloudfront.SecurityPolicyProtocol.TLS_V1_2_2021,
            enable_ipv6=True,
            # Same story as NextHostingStack: the CloudFront Security Savings
            # Bundle auto-attached this WebACL and refuses any update that
            # removes it, so it is declared to keep the template matching
            # reality. No price_class for the same reason.
            web_acl_id=(
                f"arn:aws:wafv2:us-east-1:{config.ACCOUNT}:global/webacl/"
                "CreatedByCloudFront-08fd0b43/d2318873-896e-4972-b01d-839678f6866b"
            ),
        )
        distribution.apply_removal_policy(cdk.RemovalPolicy.RETAIN)

        target = route53.RecordTarget.from_alias(_CloudFrontAlias(distribution))
        for label, name in (
            ("Apex", config.REDIRECT_DOMAIN),
            ("Www", f"www.{config.REDIRECT_DOMAIN}"),
        ):
            for cls, kind in ((route53.ARecord, "A"), (route53.AaaaRecord, "AAAA")):
                record = cls(
                    self,
                    f"Redirect{kind}Record{label}",
                    zone=zone,
                    record_name=name,
                    target=target,
                )
                record.apply_removal_policy(cdk.RemovalPolicy.RETAIN)
