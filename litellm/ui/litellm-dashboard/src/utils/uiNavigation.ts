import { getProxyBaseUrl, getUiPageUrl } from "@/components/networking";

export function navigateAfterPasswordLogin(redirectUrl: string, returnUrl: string | null): void {
  if (returnUrl) {
    navigateToUiPage(returnUrl);
    return;
  }

  const resumeUrl = (() => {
    try {
      const target = new URL(redirectUrl);
      const expected = new URL(`${getProxyBaseUrl().replace(/\/+$/, "")}/login/resume`, window.location.origin);
      const isHttp = expected.protocol === "http:" || expected.protocol === "https:";
      const hasCredentials = Boolean(expected.username || expected.password);
      return isHttp && !hasCredentials && target.href === expected.href ? expected.href : null;
    } catch {
      return null;
    }
  })();

  if (resumeUrl) {
    window.location.assign(resumeUrl);
  } else {
    navigateToUiPage(redirectUrl);
  }
}

export function navigateToUiPage(url: string, replace = false): void {
  const destination = (() => {
    try {
      const target = new URL(getUiPageUrl(url), window.location.origin);
      const isHttp = target.protocol === "http:" || target.protocol === "https:";

      return isHttp && target.origin === window.location.origin ? target.href : "/ui";
    } catch {
      return "/ui";
    }
  })();

  if (replace) {
    window.location.replace(destination);
  } else {
    window.location.assign(destination);
  }
}
