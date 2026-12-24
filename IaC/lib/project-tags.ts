import * as cdk from "aws-cdk-lib";
import * as os from "os";

/** The tag every taggable resource carries; the CloudFormation execution policy requires it on creates. */
export const PROJECT_TAG = { key: "project", value: "auto-heal" };

/**
 * Tag every resource in the app (all stacks, including any added later). Applying at the
 * App level means a newly added stack can never miss the tags.
 */
export function applyProjectTags(app: cdk.App): void {
  cdk.Tags.of(app).add(PROJECT_TAG.key, PROJECT_TAG.value);
  cdk.Tags.of(app).add("auto-delete", "no");
  cdk.Tags.of(app).add("developer", os.userInfo().username);
}
