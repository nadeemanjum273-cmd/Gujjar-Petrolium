/**
 * Type-safe API Client for Gujjar Petrolium Kot Gujjran Backend.
 * Supports JWT Bearer authentication, cookie credentials, and Phase 5 endpoints.
 */

import {
  Customer,
  Transaction,
  ReceiptQueue,
  ReminderLog,
  ReminderPreviewResponse,
  SystemSettings,
  AuditLog,
  CustomerLedgerResponse,
  OverdueReportResponse,
  PumpFinancialSummary,
  APIResponse,
  WhatsAppConversation,
  WhatsAppManualReplyResponse,
  AssistantCommandResponse,
  StaffAccount,
  StaffRole,
} from '@/types';

export function getApiBaseUrl(): string {
  const configured = (
    process.env.NEXT_PUBLIC_API_URL ||
    process.env.NEXT_PUBLIC_BACKEND_URL ||
    ''
  ).trim().replace(/\/+$/, '');

  if (configured) {
    return configured;
  }

  if (typeof window !== 'undefined') {
    const host = window.location.hostname;
    if (host === 'localhost' || host === '127.0.0.1') {
      return 'http://localhost:8000';
    }
    // In production (e.g. Vercel), use same-origin deployment instead of localhost/127.0.0.1
    return window.location.origin;
  }

  return process.env.NODE_ENV === 'development' ? 'http://localhost:8000' : '';
}

const API_PREFIX = process.env.NEXT_PUBLIC_API_V1_PREFIX || '/api/v1';
const DEV_SECRET = 'dev-session-secret-placeholder-min-32-chars';

export interface UserProfile {
  id: string;
  username: string;
  name: string;
  role: 'ADMIN' | 'MANAGER' | 'STAFF' | 'FUELER' | 'READ_ONLY';
}

export interface LoginResponseData {
  access_token: string;
  token_type: string;
  expires_in: number;
  user: UserProfile;
}

export function getStoredToken(): string | null {
  if (typeof window !== 'undefined') {
    return localStorage.getItem('auth_token');
  }
  return null;
}

export function setStoredAuth(token: string, user: UserProfile): void {
  if (typeof window !== 'undefined') {
    localStorage.setItem('auth_token', token);
    localStorage.setItem('auth_user', JSON.stringify(user));
  }
}

export function clearStoredAuth(): void {
  if (typeof window !== 'undefined') {
    localStorage.removeItem('auth_token');
    localStorage.removeItem('auth_user');
  }
}

export function getStoredUser(): UserProfile | null {
  if (typeof window !== 'undefined') {
    const raw = localStorage.getItem('auth_user');
    if (raw) {
      try {
        return JSON.parse(raw);
      } catch {
        return null;
      }
    }
  }
  return null;
}

async function fetchAPI<T>(endpoint: string, options?: RequestInit): Promise<T> {
  const baseUrl = getApiBaseUrl();
  const url = `${baseUrl}${API_PREFIX}${endpoint}`;
  const token = getStoredToken();
  const isFormData = typeof FormData !== 'undefined' && options?.body instanceof FormData;

  const headers: Record<string, string> = {
    ...(isFormData ? {} : { 'Content-Type': 'application/json' }),
    'X-Dev-Manager-Secret': DEV_SECRET,
    ...(token ? { Authorization: `Bearer ${token}` } : {}),
    ...(options?.headers as Record<string, string>),
  };

  let response: Response;
  try {
    response = await fetch(url, {
      ...options,
      headers,
      cache: 'no-store',
      credentials: 'include', // Sends HTTP-only session cookies
    });
  } catch (err: any) {
    throw new Error(
      `Backend unreachable at ${baseUrl || 'same-origin'} (${err?.message || 'Network error'}). Check NEXT_PUBLIC_API_URL / NEXT_PUBLIC_BACKEND_URL.`
    );
  }

  if (!response.ok) {
    const errorData = await response.json().catch(() => ({}));
    const message =
      errorData?.error?.message || errorData?.detail || `Request failed with status ${response.status}`;
    throw new Error(message);
  }

  const result: APIResponse<T> = await response.json();
  return result.data;
}

export const api = {
  // Authentication
  login: async (credentials: { username: string; password: string }) => {
    const res = await fetchAPI<LoginResponseData>('/auth/login', {
      method: 'POST',
      body: JSON.stringify(credentials),
    });
    setStoredAuth(res.access_token, res.user);
    return res;
  },
  logout: async () => {
    try {
      await fetchAPI<any>('/auth/logout', { method: 'POST' });
    } finally {
      clearStoredAuth();
    }
  },
  getMe: () => fetchAPI<UserProfile>('/auth/me'),

  // Health
  getHealth: () => fetch(`${getApiBaseUrl()}/health`).then((r) => r.json()),

  // Customers
  getCustomers: (search?: string, status?: string) => {
    const params = new URLSearchParams();
    if (search) params.append('search', search);
    if (status) params.append('status', status);
    const qs = params.toString();
    return fetchAPI<Customer[]>(`/customers${qs ? `?${qs}` : ''}`);
  },
  getCustomer: (id: string) => fetchAPI<Customer>(`/customers/${id}`),
  getCustomerLedger: (id: string) => fetchAPI<CustomerLedgerResponse>(`/customers/${id}/ledger`),
  createCustomer: (data: Partial<Customer>) =>
    fetchAPI<Customer>('/customers', {
      method: 'POST',
      body: JSON.stringify(data),
    }),
  updateCustomer: (id: string, data: Partial<Customer>) =>
    fetchAPI<Customer>(`/customers/${id}`, {
      method: 'PUT',
      body: JSON.stringify(data),
    }),
  deactivateCustomer: (id: string, reason?: string) =>
    fetchAPI<Customer>(`/customers/${id}/deactivate${reason ? `?reason=${encodeURIComponent(reason)}` : ''}`, {
      method: 'POST',
    }),

  // Transactions
  getTransactions: (filters?: { customerId?: string; type?: string; status?: string }) => {
    const params = new URLSearchParams();
    if (filters?.customerId) params.append('customer_id', filters.customerId);
    if (filters?.type) params.append('type', filters.type);
    if (filters?.status) params.append('status', filters.status);
    const qs = params.toString();
    return fetchAPI<Transaction[]>(`/transactions${qs ? `?${qs}` : ''}`);
  },
  getTransaction: (id: string) => fetchAPI<Transaction>(`/transactions/${id}`),
  createTransaction: (data: Partial<Transaction>) =>
    fetchAPI<Transaction>('/transactions', {
      method: 'POST',
      body: JSON.stringify(data),
    }),

  // Reports
  getOverdueReport: (thresholdDays: number = 15) =>
    fetchAPI<OverdueReportResponse>(`/reports/overdue?threshold_days=${thresholdDays}`),
  getPumpSummary: () => fetchAPI<PumpFinancialSummary>('/reports/summary'),

  // Receipts
  getReceipts: () => fetchAPI<ReceiptQueue[]>('/receipts'),
  submitReceipt: (data: Partial<ReceiptQueue>) =>
    fetchAPI<ReceiptQueue>('/receipts', {
      method: 'POST',
      body: JSON.stringify(data),
    }),
  verifyReceipt: (
    id: string,
    data: { status: 'APPROVED' | 'REJECTED'; verification_notes?: string }
  ) =>
    fetchAPI<ReceiptQueue>(`/receipts/${id}/verify`, {
      method: 'POST',
      body: JSON.stringify(data),
    }),

  // Reminders
  getReminders: () => fetchAPI<ReminderLog[]>('/reminders'),
  previewReminder: (customerId: string, overrideCooldown: boolean = false) =>
    fetchAPI<ReminderPreviewResponse>('/reminders/preview', {
      method: 'POST',
      body: JSON.stringify({ customer_id: customerId, override_cooldown: overrideCooldown }),
    }),
  sendReminder: (
    customerId: string,
    reminderType: string = 'GENTLE',
    overrideCooldown: boolean = false,
    notes?: string
  ) =>
    fetchAPI<ReminderLog>('/reminders/send', {
      method: 'POST',
      body: JSON.stringify({
        customer_id: customerId,
        reminder_type: reminderType,
        override_cooldown: overrideCooldown,
        notes,
      }),
    }),
  queueReminder: (data: Partial<ReminderLog>) =>
    fetchAPI<ReminderLog>('/reminders', {
      method: 'POST',
      body: JSON.stringify(data),
    }),

  // Scheduler
  getSchedulerStatus: () => fetchAPI<any>('/scheduler/status'),
  getSchedulerPreview: () => fetchAPI<any>('/scheduler/preview'),
  runSchedulerNow: () => fetchAPI<any>('/scheduler/run-now', { method: 'POST' }),

  // Settings
  getSettings: () => fetchAPI<SystemSettings>('/settings'),
  updateSettings: (data: Partial<SystemSettings>) =>
    fetchAPI<SystemSettings>('/settings', {
      method: 'PUT',
      body: JSON.stringify(data),
    }),

  // Audit Logs
  getAuditLogs: () => fetchAPI<AuditLog[]>('/audit'),

  // Live WhatsApp Chats (Human Takeover)
  getWhatsAppChats: () => fetchAPI<WhatsAppConversation[]>('/admin/whatsapp-chats'),
  sendWhatsAppReply: (phone: string, message: string) =>
    fetchAPI<WhatsAppManualReplyResponse>('/admin/whatsapp-reply', {
      method: 'POST',
      body: JSON.stringify({ phone, message }),
    }),

  // Multimodal AI Pump Assistant
  sendAssistantCommand: (
    payload: FormData | { message?: string; confirm?: boolean; pending_action?: Record<string, unknown> }
  ) =>
    fetchAPI<AssistantCommandResponse>('/assistant/command', {
      method: 'POST',
      body: payload instanceof FormData ? payload : JSON.stringify(payload),
    }),

  // Staff & Fueler Accounts (Manager/Admin)
  getStaffAccounts: () => fetchAPI<StaffAccount[]>('/admin/staff'),
  createStaffAccount: (payload: { username: string; name: string; password: string; role: StaffRole }) =>
    fetchAPI<StaffAccount>('/admin/staff', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
};
