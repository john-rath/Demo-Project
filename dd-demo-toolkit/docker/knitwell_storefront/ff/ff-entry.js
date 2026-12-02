// Datadog Feature Flags (OpenFeature) for the KnitWell storefront, bundled at
// image build into static/ff.js as the global `KWFlags`. The DatadogProvider
// fetches precomputed assignments for the evaluation context, sends exposures,
// and adds flag evaluations to RUM events natively (enableRumFeatureFlagTracking).
import { DatadogProvider, withTimeout } from '@datadog/openfeature-browser';
import { OpenFeature } from '@openfeature/web-sdk';

let ready = null;

export function init(config, context) {
  if (!config.applicationId || !config.clientToken) return Promise.resolve(false);
  const provider = new DatadogProvider({
    applicationId: config.applicationId,
    clientToken: config.clientToken,
    site: config.site,
    env: config.env,
    flagConfigurationFetch: withTimeout(globalThis.fetch, 5000),
  });
  ready = OpenFeature.setProviderAndWait(provider, context).then(() => true, (err) => {
    console.warn('[storefront] feature flags unavailable', err);
    return false;
  });
  return ready;
}

export async function setContext(context) {
  if (ready && (await ready)) await OpenFeature.setContext(context);
}

export async function getBoolean(key, fallback) {
  if (!ready || !(await ready)) return fallback;
  return OpenFeature.getClient().getBooleanValue(key, fallback);
}
