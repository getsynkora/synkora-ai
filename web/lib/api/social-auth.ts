/**
 * Social Authentication API Client
 *
 * Social login and account linking, against the API's /api/v1/auth routes:
 *   GET    /{provider}/login              start the provider's OAuth sign-in (also how a provider is linked)
 *   GET    /linked-providers              { providers: [{ provider, provider_email, linked_at, last_login }] }
 *   DELETE /unlink-provider/{provider}
 *   GET    /provider-status/{provider}    { linked, provider_email?, linked_at?, last_login? }
 */

import { apiClient } from './client';
import type { SocialProvider, SocialAuthProvider, ProviderStatus } from '@/types/social-auth';

const API_URL = process.env.NEXT_PUBLIC_API_URL || 'http://localhost:5001';

interface ApiLinkedProvider {
  provider: SocialProvider;
  provider_email: string | null;
  linked_at: string;
  last_login: string | null;
}

const toProvider = (p: ApiLinkedProvider): SocialAuthProvider => ({
  provider: p.provider,
  email: p.provider_email,
  linked_at: p.linked_at,
  last_login: p.last_login,
});

/**
 * The provider's OAuth sign-in URL. Linking a provider to the signed-in account goes through the same sign-in:
 * the API only links a provider whose ownership OAuth has verified.
 */
export const getLoginUrl = (provider: SocialProvider, redirectUrl?: string): Promise<{ authorization_url: string }> => {
  const params = redirectUrl ? `?${new URLSearchParams({ redirect_url: redirectUrl })}` : '';
  return Promise.resolve({ authorization_url: `${API_URL}/api/v1/auth/${provider}/login${params}` });
};

/** Social providers linked to the current account */
export const getLinkedProviders = async (): Promise<SocialAuthProvider[]> => {
  const data: { providers?: ApiLinkedProvider[] } = await apiClient.request('GET', '/api/v1/auth/linked-providers');
  return (data.providers ?? []).map(toProvider);
};

/** Unlink a social provider from the current account */
export const unlinkProvider = async (provider: SocialProvider): Promise<void> => {
  await apiClient.request('DELETE', `/api/v1/auth/unlink-provider/${provider}`);
};

/** Whether a provider is linked */
export const getProviderStatus = async (provider: SocialProvider): Promise<ProviderStatus> => {
  const data: { linked: boolean; provider_email?: string | null; linked_at?: string; last_login?: string | null } =
    await apiClient.request('GET', `/api/v1/auth/provider-status/${provider}`);
  return {
    linked: data.linked,
    provider,
    email: data.provider_email ?? null,
    linked_at: data.linked_at,
    last_login: data.last_login ?? null,
  };
};

/**
 * Handle OAuth callback (called by backend, but useful for client-side validation)
 */
export const handleCallback = async (params: URLSearchParams): Promise<void> => {
  const error = params.get('error');
  if (error) {
    throw new Error(params.get('message') || 'Authentication failed');
  }
};

// Also export as object for backward compatibility
export const socialAuthApi = {
  getLoginUrl,
  getLinkedProviders,
  unlinkProvider,
  getProviderStatus,
  handleCallback,
};
