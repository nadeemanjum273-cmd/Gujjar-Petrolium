'use client';

import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  Bot,
  CheckCircle2,
  Clock,
  MessageSquare,
  Phone,
  RefreshCw,
  Search,
  Send,
  User,
  UserCheck,
  AlertCircle,
} from 'lucide-react';
import { AppShell } from '@/components/layout/AppShell';
import { LoadingSpinner } from '@/components/ui/LoadingSpinner';
import { api, getApiBaseUrl } from '@/lib/api';
import { formatKarachiDateTime } from '@/lib/formatters';
import { useLanguage } from '@/lib/LanguageContext';
import { WhatsAppConversation } from '@/types';

export default function LiveWhatsAppChatsPage() {
  const { isUrdu } = useLanguage();
  const [conversations, setConversations] = useState<WhatsAppConversation[]>([]);
  const [selectedPhone, setSelectedPhone] = useState<string | null>(null);
  const [searchQuery, setSearchQuery] = useState('');
  const [replyText, setReplyText] = useState('');
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [sending, setSending] = useState(false);
  const [autoPoll, setAutoPoll] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [successNotice, setSuccessNotice] = useState<string | null>(null);

  const messagesEndRef = useRef<HTMLDivElement | null>(null);

  const loadChats = useCallback(async (isBackground = false) => {
    try {
      if (!isBackground) {
        setRefreshing(true);
      }
      setError(null);
      const data = await api.getWhatsAppChats();
      setConversations(data || []);
      setSelectedPhone((prev) => {
        if (prev && (data || []).some((c) => c.phone === prev)) {
          return prev;
        }
        return data && data.length > 0 ? data[0].phone : null;
      });
    } catch (err: any) {
      const target = getApiBaseUrl() || 'same-origin';
      setError(
        err?.message ||
          `Unable to reach backend API at ${target}. Please verify NEXT_PUBLIC_API_URL / NEXT_PUBLIC_BACKEND_URL.`
      );
    } finally {
      setLoading(false);
      setRefreshing(false);
    }
  }, []);

  useEffect(() => {
    loadChats(false);
  }, [loadChats]);

  // 10-second auto-polling while the tab is open
  useEffect(() => {
    if (!autoPoll) return;
    const intervalId = setInterval(() => {
      loadChats(true);
    }, 10000);
    return () => clearInterval(intervalId);
  }, [autoPoll, loadChats]);

  const filteredConversations = useMemo(() => {
    const q = searchQuery.trim().toLowerCase();
    if (!q) return conversations;
    return conversations.filter(
      (c) =>
        c.customer_name.toLowerCase().includes(q) ||
        c.phone.toLowerCase().includes(q) ||
        c.last_message.toLowerCase().includes(q)
    );
  }, [conversations, searchQuery]);

  const activeConversation = useMemo(() => {
    if (!selectedPhone) return null;
    return conversations.find((c) => c.phone === selectedPhone) || null;
  }, [conversations, selectedPhone]);

  useEffect(() => {
    messagesEndRef.current?.scrollIntoView({ behavior: 'smooth' });
  }, [activeConversation?.phone, activeConversation?.messages.length]);

  const handleSendReply = async (e?: React.FormEvent) => {
    if (e) e.preventDefault();
    if (!activeConversation || !replyText.trim() || sending) return;

    const textToSend = replyText.trim();
    setSending(true);
    setError(null);
    setSuccessNotice(null);

    try {
      await api.sendWhatsAppReply(activeConversation.phone, textToSend);
      setReplyText('');
      setSuccessNotice(
        isUrdu
          ? `دستی جواب (${activeConversation.phone}) پر ارسال کر دیا گیا۔`
          : `Manual reply sent to ${activeConversation.phone}.`
      );
      await loadChats(true);
    } catch (err: any) {
      setError(err?.message || 'Failed to send manual WhatsApp reply.');
    } finally {
      setSending(false);
    }
  };

  return (
    <AppShell>
      <div className="space-y-4">
        {/* Page Header */}
        <div className="flex flex-col sm:flex-row sm:items-center sm:justify-between gap-3 bg-white border border-slate-200/80 rounded-2xl p-4 shadow-xs">
          <div className="flex items-center gap-3">
            <div className="w-10 h-10 rounded-xl bg-gradient-to-tr from-emerald-600 to-teal-500 text-white flex items-center justify-center shadow-sm">
              <MessageSquare className="w-5 h-5" />
            </div>
            <div>
              <h1 className="text-lg font-extrabold text-slate-900">
                {isUrdu ? '💬 لائیو واٹس ایپ چیٹس (Human Takeover)' : '💬 Live WhatsApp Chats'}
              </h1>
              <p className="text-xs text-slate-500">
                {isUrdu
                  ? 'کسٹمرز کی لائیو گفتگو دیکھیں اور ضرورت کے مطابق خود دستی جواب ارسال کریں۔'
                  : 'Monitor live AI Bot & customer threads in real time and reply manually as Manager.'}
              </p>
            </div>
          </div>

          <div className="flex items-center gap-2.5 flex-wrap">
            <label className="inline-flex items-center gap-2 px-3 py-2 rounded-xl bg-slate-50 border border-slate-200 text-xs font-semibold text-slate-700 cursor-pointer select-none">
              <input
                type="checkbox"
                checked={autoPoll}
                onChange={(e) => setAutoPoll(e.target.checked)}
                className="rounded border-slate-300 text-teal-600 focus:ring-teal-500"
              />
              <Clock className="w-3.5 h-3.5 text-teal-600" />
              <span>{isUrdu ? 'آٹو ریفریش (10s)' : 'Auto-poll (10s)'}</span>
            </label>

            <button
              type="button"
              onClick={() => loadChats(false)}
              disabled={refreshing}
              className="inline-flex items-center gap-2 px-4 py-2 rounded-xl bg-teal-600 hover:bg-teal-700 disabled:opacity-60 text-white text-xs font-bold shadow-xs transition-colors cursor-pointer"
            >
              <RefreshCw className={`w-3.5 h-3.5 ${refreshing ? 'animate-spin' : ''}`} />
              <span>Refresh Chats</span>
            </button>
          </div>
        </div>

        {/* Alerts */}
        {error && (
          <div className="flex items-center justify-between gap-3 p-3.5 rounded-xl bg-rose-50 border border-rose-200 text-rose-800 text-xs font-semibold">
            <div className="flex items-center gap-2.5 min-w-0">
              <AlertCircle className="w-4 h-4 flex-shrink-0 text-rose-600" />
              <span className="break-words">{error}</span>
            </div>
            <button
              type="button"
              onClick={() => loadChats(false)}
              className="px-3 py-1.5 rounded-lg bg-rose-600 hover:bg-rose-700 text-white text-[11px] font-bold flex-shrink-0 cursor-pointer"
            >
              {isUrdu ? 'دوبارہ کوشش کریں' : 'Retry'}
            </button>
          </div>
        )}
        {successNotice && (
          <div className="flex items-center gap-2.5 p-3 rounded-xl bg-emerald-50 border border-emerald-200 text-emerald-800 text-xs font-semibold">
            <CheckCircle2 className="w-4 h-4 flex-shrink-0 text-emerald-600" />
            <span>{successNotice}</span>
          </div>
        )}

        {/* WhatsApp-Web Split-Pane Inbox */}
        <div
          dir="ltr"
          className="bg-white border border-slate-200/90 rounded-2xl shadow-sm overflow-hidden grid grid-cols-1 lg:grid-cols-12 h-[calc(100vh-260px)] min-h-[540px]"
        >
          {/* Left Sidebar: Contacts List */}
          <div className="lg:col-span-4 border-b lg:border-b-0 lg:border-r border-slate-200 flex flex-col bg-slate-50/70 min-h-0">
            <div className="p-3 border-b border-slate-200 bg-white">
              <div className="relative">
                <Search className="w-4 h-4 text-slate-400 absolute left-3 top-1/2 -translate-y-1/2" />
                <input
                  type="text"
                  value={searchQuery}
                  onChange={(e) => setSearchQuery(e.target.value)}
                  placeholder="Search customer name or phone..."
                  className="w-full pl-9 pr-3 py-2 text-xs bg-slate-100/80 border border-slate-200 rounded-xl focus:outline-none focus:ring-2 focus:ring-teal-500 focus:bg-white text-slate-800"
                />
              </div>
              <div className="mt-2 flex items-center justify-between text-[11px] text-slate-500 font-medium px-1">
                <span>{filteredConversations.length} conversation(s)</span>
                <span className="text-emerald-600 font-semibold">Chat_Logs Live</span>
              </div>
            </div>

            <div className="flex-1 overflow-y-auto divide-y divide-slate-200/70">
              {loading ? (
                <div className="p-8 flex justify-center">
                  <LoadingSpinner />
                </div>
              ) : filteredConversations.length === 0 ? (
                <div className="p-8 text-center text-xs text-slate-500">
                  No WhatsApp conversations found yet.
                </div>
              ) : (
                filteredConversations.map((conv) => {
                  const isSelected = conv.phone === selectedPhone;
                  return (
                    <button
                      key={conv.phone}
                      type="button"
                      onClick={() => setSelectedPhone(conv.phone)}
                      className={`w-full text-left p-3.5 transition-colors flex items-start gap-3 cursor-pointer ${
                        isSelected
                          ? 'bg-teal-50/90 border-l-4 border-l-teal-600'
                          : 'hover:bg-white'
                      }`}
                    >
                      <div
                        className={`w-10 h-10 rounded-full flex items-center justify-center flex-shrink-0 font-bold text-xs ${
                          isSelected
                            ? 'bg-teal-600 text-white'
                            : 'bg-slate-200 text-slate-700'
                        }`}
                      >
                        <User className="w-4 h-4" />
                      </div>
                      <div className="min-w-0 flex-1">
                        <div className="flex items-center justify-between gap-2">
                          <span className="font-bold text-xs text-slate-900 truncate">
                            {conv.customer_name || conv.phone}
                          </span>
                          <span className="text-[10px] text-slate-400 flex-shrink-0 font-mono">
                            {conv.last_timestamp ? formatKarachiDateTime(conv.last_timestamp) : ''}
                          </span>
                        </div>
                        <div className="text-[11px] text-teal-700 font-mono mt-0.5 flex items-center gap-1">
                          <Phone className="w-3 h-3" />
                          <span>+{conv.phone}</span>
                        </div>
                        <div className="flex items-center justify-between gap-2 mt-1">
                          <p dir="auto" className="text-xs text-slate-600 truncate">
                            {conv.last_message || '—'}
                          </p>
                          {conv.unread_count > 0 && (
                            <span className="px-1.5 py-0.5 rounded-full bg-emerald-600 text-white text-[10px] font-bold flex-shrink-0">
                              {conv.unread_count}
                            </span>
                          )}
                        </div>
                      </div>
                    </button>
                  );
                })
              )}
            </div>
          </div>

          {/* Right Pane: Active Conversation & Manual Reply */}
          <div className="lg:col-span-8 flex flex-col bg-[#efeae2]/50 min-h-0">
            {!activeConversation ? (
              <div className="flex-1 flex flex-col items-center justify-center text-slate-400 p-8 text-center">
                <MessageSquare className="w-12 h-12 mb-3 text-slate-300" />
                <p className="text-sm font-semibold text-slate-600">
                  Select a customer chat from the left sidebar
                </p>
                <p className="text-xs text-slate-400 mt-1">
                  All inbound customer texts, AI Bot replies, and Manager manual replies appear here.
                </p>
              </div>
            ) : (
              <>
                {/* Active Chat Header */}
                <div className="px-4 py-3 bg-white border-b border-slate-200 flex items-center justify-between gap-3">
                  <div className="flex items-center gap-3 min-w-0">
                    <div className="w-9 h-9 rounded-full bg-teal-600 text-white flex items-center justify-center flex-shrink-0">
                      <User className="w-4 h-4" />
                    </div>
                    <div className="min-w-0">
                      <h2 className="text-sm font-extrabold text-slate-900 truncate">
                        {activeConversation.customer_name || activeConversation.phone}
                      </h2>
                      <p className="text-[11px] text-slate-500 font-mono">
                        +{activeConversation.phone} • {activeConversation.messages.length} message(s)
                      </p>
                    </div>
                  </div>
                  <span className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full bg-emerald-50 border border-emerald-200 text-emerald-700 text-[11px] font-bold">
                    <span className="w-2 h-2 rounded-full bg-emerald-500 animate-pulse" />
                    WhatsApp Cloud API
                  </span>
                </div>

                {/* Message Thread */}
                <div className="flex-1 overflow-y-auto p-4 space-y-3">
                  {activeConversation.messages.map((msg, idx) => {
                    const isCustomer = msg.sender_type === 'Customer' || msg.direction === 'INBOUND';
                    const isAdminManual = msg.sender_type === 'Admin_Manual';

                    if (isCustomer) {
                      return (
                        <div key={`${msg.timestamp}-${idx}`} className="flex justify-start">
                          <div className="max-w-[80%] sm:max-w-[72%] rounded-2xl rounded-tl-sm bg-white border border-slate-200/90 px-3.5 py-2.5 shadow-xs text-slate-800">
                            <div className="flex items-center gap-2 mb-1">
                              <span className="inline-flex items-center gap-1 text-[10px] font-bold px-2 py-0.5 rounded-full bg-slate-100 text-slate-600">
                                <User className="w-3 h-3" />
                                {msg.customer_name || 'Customer'}
                              </span>
                            </div>
                            <p dir="auto" className="text-xs sm:text-[13px] whitespace-pre-wrap leading-relaxed">
                              {msg.message_text}
                            </p>
                            <div className="mt-1.5 text-[10px] text-slate-400 font-mono text-right">
                              {msg.timestamp ? formatKarachiDateTime(msg.timestamp) : ''}
                            </div>
                          </div>
                        </div>
                      );
                    }

                    if (isAdminManual) {
                      return (
                        <div key={`${msg.timestamp}-${idx}`} className="flex justify-end">
                          <div className="max-w-[80%] sm:max-w-[72%] rounded-2xl rounded-tr-sm bg-gradient-to-br from-teal-600 to-sky-600 text-white px-3.5 py-2.5 shadow-sm">
                            <div className="flex items-center justify-end gap-2 mb-1">
                              <span className="inline-flex items-center gap-1 text-[10px] font-bold px-2 py-0.5 rounded-full bg-white/20 text-white border border-white/25">
                                <UserCheck className="w-3 h-3" />
                                👤 Manager Reply
                              </span>
                            </div>
                            <p dir="auto" className="text-xs sm:text-[13px] whitespace-pre-wrap leading-relaxed">
                              {msg.message_text}
                            </p>
                            <div className="mt-1.5 text-[10px] text-teal-100 font-mono text-right">
                              {msg.timestamp ? formatKarachiDateTime(msg.timestamp) : ''}
                            </div>
                          </div>
                        </div>
                      );
                    }

                    // AI Bot reply
                    return (
                      <div key={`${msg.timestamp}-${idx}`} className="flex justify-end">
                        <div className="max-w-[80%] sm:max-w-[72%] rounded-2xl rounded-tr-sm bg-emerald-50 border border-emerald-200 px-3.5 py-2.5 shadow-xs text-slate-900">
                          <div className="flex items-center justify-end gap-2 mb-1">
                            <span className="inline-flex items-center gap-1 text-[10px] font-bold px-2 py-0.5 rounded-full bg-emerald-100 text-emerald-800 border border-emerald-200">
                              <Bot className="w-3 h-3" />
                              🤖 AI Bot
                            </span>
                          </div>
                          <p dir="auto" className="text-xs sm:text-[13px] whitespace-pre-wrap leading-relaxed">
                            {msg.message_text}
                          </p>
                          <div className="mt-1.5 text-[10px] text-emerald-700/70 font-mono text-right">
                            {msg.timestamp ? formatKarachiDateTime(msg.timestamp) : ''}
                          </div>
                        </div>
                      </div>
                    );
                  })}
                  <div ref={messagesEndRef} />
                </div>

                {/* Bottom Manual Reply Box */}
                <form
                  onSubmit={handleSendReply}
                  className="p-3 bg-white border-t border-slate-200 flex items-end gap-2.5"
                >
                  <textarea
                    rows={2}
                    value={replyText}
                    onChange={(e) => setReplyText(e.target.value)}
                    onKeyDown={(e) => {
                      if (e.key === 'Enter' && !e.shiftKey) {
                        e.preventDefault();
                        handleSendReply();
                      }
                    }}
                    placeholder={`Type a manual WhatsApp reply to +${activeConversation.phone}...`}
                    className="flex-1 resize-none rounded-xl border border-slate-300 bg-slate-50 px-3.5 py-2 text-xs sm:text-sm text-slate-900 focus:outline-none focus:ring-2 focus:ring-teal-500 focus:bg-white"
                  />
                  <button
                    type="submit"
                    disabled={sending || !replyText.trim()}
                    className="inline-flex items-center gap-2 px-4 py-2.5 rounded-xl bg-teal-600 hover:bg-teal-700 disabled:opacity-50 text-white text-xs font-bold shadow-xs transition-colors cursor-pointer flex-shrink-0"
                  >
                    <Send className="w-4 h-4" />
                    <span>{sending ? 'Sending...' : 'Send Reply'}</span>
                  </button>
                </form>
              </>
            )}
          </div>
        </div>
      </div>
    </AppShell>
  );
}
