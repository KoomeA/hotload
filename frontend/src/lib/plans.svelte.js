import { api } from './api.js';

/**
 * Whether any plan can be bought on this server (a payment method is configured). A free-only server says nothing about
 * Premium or Pro instead of advertising plans nobody can buy. Loaded once and shared; false until known.
 */
export const shop = $state({ canBuy: false });

let loading = null;
export function loadShop() {
  loading ??= api('/api/v1/billing/plans')
    .then((c) => (shop.canBuy = c.plans.length > 0))
    .catch(() => (loading = null)); // try again next time
  return loading;
}
