'use client';

import React, { useEffect, useMemo, useRef, useState } from 'react';
import {
  Bot,
  Camera,
  CheckCircle2,
  FileImage,
  Maximize2,
  Mic,
  MicOff,
  Minimize2,
  Send,
  ShieldAlert,
  Sparkles,
  User,
  X,
  XCircle,
} from 'lucide-react';
import { api, getStoredUser, UserProfile } from '@/lib/api';
import { AssistantConfirmationCard } from '@/types';

interface ChatMessageItem {
  id: string;
  sender: 'user' | 'assistant' | 'error';
  text: string;
  imagePreview?: string;
  confirmationCard?: AssistantConfirmationCard;
  confirmed?: boolean;
  cancelled?: boolean;
}

export const OPEN_ASSISTANT_EVENT = 'open-gujjar-assistant';

export function triggerDashboardAssistant() {
  if (typeof window !== 'undefined') {
    window.dispatchEvent(new CustomEvent(OPEN_ASSISTANT_EVENT));
  }
}

export function DashboardAssistant() {
  const [isOpen, setIsOpen] = useState(false);
  const [isDocked, setIsDocked] = useState(false);
  const [user, setUser] = useState<UserProfile | null>(null);
  const [inputText, setInputText] = useState('');
  const [selectedImage, setSelectedImage] = useState<File | null>(null);
  const [imagePreviewUrl, setImagePreviewUrl] = useState<string | null>(null);
  const [voiceLang, setVoiceLang] = useState<'ur-PK' | 'en-US'>('ur-PK');
  const [isRecording, setIsRecording] = useState(false);
  const [loading, setLoading] = useState(false);
  const [confirmingId, setConfirmingId] = useState<string | null>(null);
  const [messages, setMessages] = useState<ChatMessageItem[]>([]);

  const cameraInputRef = useRef<HTMLInputElement | null>(null);
  const galleryInputRef = useRef<HTMLInputElement | null>(null);
  const recognitionRef = useRef<any>(null);
  const mediaRecorderRef = useRef<MediaRecorder | null>(null);
  const audioChunksRef = useRef<Blob[]>([]);
  const messagesEndRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    const stored = getStoredUser();
    setUser(stored);

    const handleOpen = () => setIsOpen(true);
    window.addEventListener(OPEN_ASSISTANT_EVENT, handleOpen);
    return () => window.removeEventListener(OPEN_ASSISTANT_EVENT, handleOpen);
  }, []);

  const effectiveRole = useMemo(() => {
    return (user?.role || 'MANAGER').toUpperCase();
  }, [user]);

  const isFueler = effectiveRole === 'FUELER';

  useEffect(() => {
    if (messages.length === 0) {
      setMessages([
        {
          id: 'welcome',
          sender: 'assistant',
          text: isFueler
            ? 'السلام علیکم! میں گجر پیٹرولیم AI اسسٹنٹ ہوں (Fueler Mode)۔\nآپ گاہک کا کھاتہ/لمٹ چیک کر سکتے ہیں یا پرچی کی تصویر/آواز سے Pending فیولنگ انٹری درج کر سکتے ہیں۔'
            : 'السلام علیکم! میں گجر پیٹرولیم AI پمپ اسسٹنٹ ہوں۔\nٹیکسٹ، آواز، کیمرہ یا گیلری تصویر کے ذریعے کھاتہ چیک کریں، پمپ سمری دیکھیں یا فیول/ادائیگی انٹری محفوظ کریں۔',
        },
      ]);
    }
  }, [isFueler, messages.length]);

  useEffect(() => {
    messagesEndRef.current?.scrollIntoView({ behavior: 'smooth' });
  }, [messages, isOpen]);

  const quickChips = useMemo(() => {
    if (isFueler) {
      return [
        { label: 'Check Customer Khata', prompt: 'Check customer khata for ', needsInput: true },
        { label: 'Scan Fueling Parchi', action: 'camera' as const },
      ];
    }
    return [
      { label: "Today's Total Summary", prompt: "Today's total summary", needsInput: false },
      { label: 'Add Fueling Entry', prompt: '50 liter Diesel for ', needsInput: true },
      { label: 'Verify Payment Slip', action: 'gallery' as const },
    ];
  }, [isFueler]);

  const handleImageSelect = (file: File | null) => {
    if (!file) return;
    setSelectedImage(file);
    const reader = new FileReader();
    reader.onload = () => setImagePreviewUrl(String(reader.result || ''));
    reader.readAsDataURL(file);
  };

  const clearSelectedImage = () => {
    setSelectedImage(null);
    setImagePreviewUrl(null);
    if (cameraInputRef.current) cameraInputRef.current.value = '';
    if (galleryInputRef.current) galleryInputRef.current.value = '';
  };

  const sendCommand = async (textOverride?: string, audioBlob?: Blob) => {
    const messageToSend = (textOverride !== undefined ? textOverride : inputText).trim();
    if (!messageToSend && !selectedImage && !audioBlob) return;
    if (loading) return;

    const userMsgId = `u-${Date.now()}`;
    const displayMsg =
      messageToSend ||
      (selectedImage ? `📷 Uploaded: ${selectedImage.name}` : '🎤 Voice command sent');

    setMessages((prev) => [
      ...prev,
      {
        id: userMsgId,
        sender: 'user',
        text: displayMsg,
        imagePreview: imagePreviewUrl || undefined,
      },
    ]);

    if (textOverride === undefined) setInputText('');
    const imageToUpload = selectedImage;
    clearSelectedImage();
    setLoading(true);

    try {
      let res;
      if (imageToUpload || audioBlob) {
        const fd = new FormData();
        fd.append('message', messageToSend);
        fd.append('confirm', 'false');
        if (imageToUpload) fd.append('image', imageToUpload);
        if (audioBlob) fd.append('audio', audioBlob, 'voice-command.webm');
        res = await api.sendAssistantCommand(fd);
      } else {
        res = await api.sendAssistantCommand({
          message: messageToSend,
          confirm: false,
        });
      }

      setMessages((prev) => [
        ...prev,
        {
          id: `a-${Date.now()}`,
          sender: 'assistant',
          text: res.reply,
          confirmationCard: res.requires_confirmation ? res.confirmation_card : undefined,
        },
      ]);
    } catch (err: any) {
      setMessages((prev) => [
        ...prev,
        {
          id: `e-${Date.now()}`,
          sender: 'error',
          text: err?.message || 'AI اسسٹنٹ سے رابطے میں خرابی پیش آئی۔',
        },
      ]);
    } finally {
      setLoading(false);
    }
  };

  const handleConfirmCard = async (msgId: string, card: AssistantConfirmationCard) => {
    setConfirmingId(msgId);
    try {
      const res = await api.sendAssistantCommand({
        confirm: true,
        pending_action: card as unknown as Record<string, unknown>,
      });
      setMessages((prev) => [
        ...prev.map((m) => (m.id === msgId ? { ...m, confirmed: true } : m)),
        {
          id: `ac-${Date.now()}`,
          sender: 'assistant',
          text: res.reply,
        },
      ]);
    } catch (err: any) {
      setMessages((prev) => [
        ...prev,
        {
          id: `ec-${Date.now()}`,
          sender: 'error',
          text: err?.message || 'Google Sheet میں محفوظ کرتے وقت خرابی پیش آئی۔',
        },
      ]);
    } finally {
      setConfirmingId(null);
    }
  };

  const handleCancelCard = (msgId: string) => {
    setMessages((prev) => [
      ...prev.map((m) => (m.id === msgId ? { ...m, cancelled: true } : m)),
      {
        id: `cancel-${Date.now()}`,
        sender: 'assistant',
        text: 'انٹری منسوخ کر دی گئی ہے۔ Google Sheet میں کوئی تبدیلی نہیں کی گئی۔',
      },
    ]);
  };

  const toggleVoiceInput = async () => {
    if (isRecording) {
      try {
        recognitionRef.current?.stop();
      } catch {
        // ignore
      }
      try {
        if (mediaRecorderRef.current && mediaRecorderRef.current.state !== 'inactive') {
          mediaRecorderRef.current.stop();
        }
      } catch {
        // ignore
      }
      setIsRecording(false);
      return;
    }

    const SpeechRecognition =
      typeof window !== 'undefined'
        ? (window as any).SpeechRecognition || (window as any).webkitSpeechRecognition
        : null;

    if (SpeechRecognition) {
      try {
        const recognition = new SpeechRecognition();
        recognition.lang = voiceLang;
        recognition.interimResults = false;
        recognition.maxAlternatives = 1;
        recognitionRef.current = recognition;

        recognition.onresult = (event: any) => {
          const transcript = event?.results?.[0]?.[0]?.transcript || '';
          if (transcript) {
            setInputText((prev) => (prev ? `${prev} ${transcript}` : transcript));
          }
          setIsRecording(false);
        };
        recognition.onerror = () => {
          setIsRecording(false);
        };
        recognition.onend = () => {
          setIsRecording(false);
        };
        setIsRecording(true);
        recognition.start();
        return;
      } catch {
        setIsRecording(false);
      }
    }

    // Audio recording fallback uploaded directly to Gemini multimodal endpoint
    if (typeof navigator !== 'undefined' && navigator.mediaDevices?.getUserMedia) {
      try {
        const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
        const recorder = new MediaRecorder(stream);
        audioChunksRef.current = [];
        mediaRecorderRef.current = recorder;

        recorder.ondataavailable = (ev) => {
          if (ev.data.size > 0) audioChunksRef.current.push(ev.data);
        };
        recorder.onstop = () => {
          stream.getTracks().forEach((t) => t.stop());
          const blob = new Blob(audioChunksRef.current, { type: 'audio/webm' });
          if (blob.size > 0) {
            sendCommand('', blob);
          }
          setIsRecording(false);
        };
        setIsRecording(true);
        recorder.start();
      } catch {
        setMessages((prev) => [
          ...prev,
          {
            id: `mic-err-${Date.now()}`,
            sender: 'error',
            text: 'مائیکروفون تک رسائی نہیں ملی۔ برائے مہربانی براؤزر پرمیشن چیک کریں۔',
          },
        ]);
      }
    }
  };

  if (!isOpen) {
    return (
      <button
        type="button"
        onClick={() => setIsOpen(true)}
        className="fixed bottom-14 right-5 z-50 inline-flex items-center gap-2.5 px-4 py-3 rounded-2xl bg-gradient-to-r from-slate-900 via-emerald-800 to-teal-700 text-white shadow-xl shadow-emerald-950/30 border border-emerald-400/30 hover:scale-[1.03] transition-all cursor-pointer"
        aria-label="Open AI Pump Assistant"
      >
        <div className="w-8 h-8 rounded-xl bg-emerald-400/20 border border-emerald-300/40 flex items-center justify-center">
          <Sparkles className="w-4 h-4 text-emerald-300 animate-pulse" />
        </div>
        <div className="text-left">
          <div className="text-xs font-extrabold tracking-tight">AI Pump Assistant</div>
          <div className="text-[10px] text-emerald-200 font-semibold">
            {isFueler ? 'Fueler Mode' : 'Manager / Admin'}
          </div>
        </div>
      </button>
    );
  }

  return (
    <div
      dir="ltr"
      className={`fixed z-50 flex flex-col bg-white border border-slate-200 shadow-2xl overflow-hidden transition-all ${
        isDocked
          ? 'bottom-12 right-4 left-4 sm:left-auto sm:w-[540px] h-[80vh] rounded-2xl'
          : 'bottom-14 right-4 w-[calc(100vw-2rem)] sm:w-[420px] h-[590px] max-h-[82vh] rounded-2xl'
      }`}
    >
      {/* Emerald / Navy Header */}
      <div className="bg-gradient-to-r from-slate-900 via-slate-800 to-emerald-900 text-white px-4 py-3 flex items-center justify-between gap-2">
        <div className="flex items-center gap-2.5 min-w-0">
          <div className="w-9 h-9 rounded-xl bg-emerald-500/20 border border-emerald-400/40 flex items-center justify-center flex-shrink-0">
            <Bot className="w-5 h-5 text-emerald-300" />
          </div>
          <div className="min-w-0">
            <div className="text-xs sm:text-sm font-extrabold truncate flex items-center gap-1.5">
              <span>AI Pump Assistant</span>
              <span className="text-[10px] px-2 py-0.5 rounded-full bg-emerald-500/25 border border-emerald-400/40 text-emerald-200 font-bold">
                {effectiveRole}
              </span>
            </div>
            <p className="text-[10px] text-slate-300 truncate">
              Text • Voice ({voiceLang}) • Camera • Live Sheets
            </p>
          </div>
        </div>

        <div className="flex items-center gap-1">
          <button
            type="button"
            onClick={() => setVoiceLang((prev) => (prev === 'ur-PK' ? 'en-US' : 'ur-PK'))}
            className="px-2 py-1 rounded-lg bg-white/10 hover:bg-white/20 text-[10px] font-bold text-emerald-200 cursor-pointer"
            title="Toggle Voice Language"
          >
            {voiceLang === 'ur-PK' ? 'UR' : 'EN'}
          </button>
          <button
            type="button"
            onClick={() => setIsDocked((d) => !d)}
            className="p-1.5 rounded-lg hover:bg-white/15 text-slate-200 cursor-pointer"
            title={isDocked ? 'Compact View' : 'Expand / Dock'}
          >
            {isDocked ? <Minimize2 className="w-4 h-4" /> : <Maximize2 className="w-4 h-4" />}
          </button>
          <button
            type="button"
            onClick={() => setIsOpen(false)}
            className="p-1.5 rounded-lg hover:bg-white/15 text-slate-200 cursor-pointer"
            title="Close Assistant"
          >
            <X className="w-4 h-4" />
          </button>
        </div>
      </div>

      {/* Role-Aware Quick-Action Chips */}
      <div className="px-3 py-2 bg-slate-50 border-b border-slate-200 flex items-center gap-1.5 overflow-x-auto">
        {quickChips.map((chip) => (
          <button
            key={chip.label}
            type="button"
            onClick={() => {
              if ('action' in chip && chip.action === 'camera') {
                cameraInputRef.current?.click();
              } else if ('action' in chip && chip.action === 'gallery') {
                galleryInputRef.current?.click();
              } else if ('prompt' in chip) {
                if (chip.needsInput) {
                  setInputText(chip.prompt);
                } else {
                  sendCommand(chip.prompt);
                }
              }
            }}
            className="px-2.5 py-1 rounded-full bg-white hover:bg-emerald-50 border border-slate-200 hover:border-emerald-300 text-[11px] font-bold text-slate-700 hover:text-emerald-800 whitespace-nowrap transition-colors cursor-pointer"
          >
            {chip.label}
          </button>
        ))}
      </div>

      {/* Messages Feed */}
      <div className="flex-1 overflow-y-auto p-3.5 space-y-3 bg-slate-50/50">
        {messages.map((msg) => {
          if (msg.sender === 'user') {
            return (
              <div key={msg.id} className="flex justify-end">
                <div className="max-w-[85%] rounded-2xl rounded-tr-sm bg-slate-900 text-white px-3.5 py-2.5 text-xs shadow-xs space-y-2">
                  {msg.imagePreview && (
                    <img
                      src={msg.imagePreview}
                      alt="Uploaded slip or parchi"
                      className="max-h-40 rounded-lg border border-slate-700 object-contain"
                    />
                  )}
                  <div className="flex items-center gap-1.5 text-[10px] text-emerald-300 font-bold">
                    <User className="w-3 h-3" />
                    <span>{user?.name || 'You'}</span>
                  </div>
                  <p dir="auto" className="whitespace-pre-wrap leading-relaxed">
                    {msg.text}
                  </p>
                </div>
              </div>
            );
          }

          if (msg.sender === 'error') {
            return (
              <div key={msg.id} className="flex justify-start">
                <div className="max-w-[88%] rounded-2xl rounded-tl-sm bg-rose-50 border border-rose-200 text-rose-800 px-3.5 py-2.5 text-xs flex items-start gap-2">
                  <ShieldAlert className="w-4 h-4 text-rose-600 flex-shrink-0 mt-0.5" />
                  <p dir="auto" className="whitespace-pre-wrap leading-relaxed">
                    {msg.text}
                  </p>
                </div>
              </div>
            );
          }

          return (
            <div key={msg.id} className="flex justify-start">
              <div className="max-w-[90%] rounded-2xl rounded-tl-sm bg-white border border-slate-200 text-slate-800 px-3.5 py-2.5 text-xs shadow-xs space-y-2.5">
                <div className="flex items-center gap-1.5 text-[10px] font-bold text-emerald-700">
                  <Bot className="w-3.5 h-3.5" />
                  <span>Gujjar AI Assistant</span>
                </div>
                <p dir="auto" className="whitespace-pre-wrap leading-relaxed">
                  {msg.text}
                </p>

                {/* Interactive Confirmation Card */}
                {msg.confirmationCard && (
                  <div className="mt-2 rounded-xl border border-emerald-200 bg-emerald-50/70 p-3 space-y-2 text-[11px]">
                    <div className="flex items-center justify-between font-extrabold text-emerald-900 border-b border-emerald-200/80 pb-1.5">
                      <span>
                        {msg.confirmationCard.action_type === 'ADD_FUEL_ENTRY'
                          ? '⛽ Fuel Entry Preview'
                          : '🧾 Payment Slip Preview'}
                      </span>
                      <span className="px-2 py-0.5 rounded-full bg-white border border-emerald-300 text-[10px] font-mono text-emerald-800">
                        {msg.confirmationCard.target_status}
                      </span>
                    </div>

                    <div className="grid grid-cols-2 gap-x-3 gap-y-1 text-slate-700">
                      <div>
                        <span className="text-slate-500">Customer:</span>{' '}
                        <strong className="text-slate-900">
                          {msg.confirmationCard.customer_name} ({msg.confirmationCard.customer_id})
                        </strong>
                      </div>
                      {msg.confirmationCard.vehicle_no && (
                        <div>
                          <span className="text-slate-500">Vehicle:</span>{' '}
                          <strong className="font-mono text-slate-900">
                            {msg.confirmationCard.vehicle_no}
                          </strong>
                        </div>
                      )}
                      {msg.confirmationCard.fuel_type && (
                        <div>
                          <span className="text-slate-500">Fuel:</span>{' '}
                          <strong>{msg.confirmationCard.fuel_type}</strong>
                        </div>
                      )}
                      {msg.confirmationCard.liters && (
                        <div>
                          <span className="text-slate-500">Liters / Rate:</span>{' '}
                          <strong className="font-mono">
                            {msg.confirmationCard.liters}L @ {msg.confirmationCard.rate}
                          </strong>
                        </div>
                      )}
                      {msg.confirmationCard.bank_name && (
                        <div>
                          <span className="text-slate-500">Bank:</span>{' '}
                          <strong>{msg.confirmationCard.bank_name}</strong>
                        </div>
                      )}
                      {msg.confirmationCard.transaction_id && (
                        <div>
                          <span className="text-slate-500">TID:</span>{' '}
                          <strong className="font-mono">{msg.confirmationCard.transaction_id}</strong>
                        </div>
                      )}
                      <div className="col-span-2 pt-1 text-xs">
                        <span className="text-slate-500">Total Amount:</span>{' '}
                        <strong className="text-emerald-800 font-mono">
                          PKR {Number(msg.confirmationCard.amount_pkr || 0).toLocaleString()}
                        </strong>
                      </div>
                    </div>

                    {msg.confirmed ? (
                      <div className="flex items-center gap-1.5 text-emerald-700 font-bold pt-1">
                        <CheckCircle2 className="w-4 h-4" />
                        <span>Confirmed & Saved to Google Sheet</span>
                      </div>
                    ) : msg.cancelled ? (
                      <div className="flex items-center gap-1.5 text-slate-500 font-bold pt-1">
                        <XCircle className="w-4 h-4" />
                        <span>Cancelled</span>
                      </div>
                    ) : (
                      <div className="flex items-center gap-2 pt-1.5">
                        <button
                          type="button"
                          disabled={confirmingId === msg.id}
                          onClick={() => handleConfirmCard(msg.id, msg.confirmationCard!)}
                          className="flex-1 inline-flex items-center justify-center gap-1.5 px-3 py-1.5 rounded-lg bg-emerald-600 hover:bg-emerald-700 disabled:opacity-50 text-white font-bold text-[11px] cursor-pointer"
                        >
                          <CheckCircle2 className="w-3.5 h-3.5" />
                          <span>
                            {confirmingId === msg.id ? 'Saving...' : 'Confirm & Save to Sheet'}
                          </span>
                        </button>
                        <button
                          type="button"
                          disabled={confirmingId === msg.id}
                          onClick={() => handleCancelCard(msg.id)}
                          className="px-3 py-1.5 rounded-lg bg-white hover:bg-slate-100 border border-slate-300 text-slate-700 font-bold text-[11px] cursor-pointer"
                        >
                          Cancel
                        </button>
                      </div>
                    )}
                  </div>
                )}
              </div>
            </div>
          );
        })}
        {loading && (
          <div className="flex justify-start">
            <div className="px-3.5 py-2 rounded-2xl bg-white border border-slate-200 text-xs text-slate-500 animate-pulse">
              Analyzing with Gemini AI & querying live Google Sheets...
            </div>
          </div>
        )}
        <div ref={messagesEndRef} />
      </div>

      {/* Selected Image Preview Strip */}
      {imagePreviewUrl && (
        <div className="px-3 py-2 bg-emerald-50 border-t border-emerald-200 flex items-center justify-between gap-2">
          <div className="flex items-center gap-2 min-w-0">
            <img
              src={imagePreviewUrl}
              alt="Preview"
              className="w-10 h-10 rounded-lg object-cover border border-emerald-300"
            />
            <span className="text-[11px] font-semibold text-emerald-900 truncate">
              {selectedImage?.name}
            </span>
          </div>
          <button
            type="button"
            onClick={clearSelectedImage}
            className="p-1 text-emerald-700 hover:text-rose-600 cursor-pointer"
          >
            <X className="w-4 h-4" />
          </button>
        </div>
      )}

      {/* Hidden Multimodal Inputs (Direct Back Camera + Gallery) */}
      <input
        ref={cameraInputRef}
        type="file"
        accept="image/*"
        capture="environment"
        className="hidden"
        onChange={(e) => handleImageSelect(e.target.files?.[0] || null)}
      />
      <input
        ref={galleryInputRef}
        type="file"
        accept="image/*"
        className="hidden"
        onChange={(e) => handleImageSelect(e.target.files?.[0] || null)}
      />

      {/* 4-Mode Input Bar */}
      <form
        onSubmit={(e) => {
          e.preventDefault();
          sendCommand();
        }}
        className="p-2.5 bg-white border-t border-slate-200 flex items-center gap-1.5"
      >
        <button
          type="button"
          onClick={toggleVoiceInput}
          className={`p-2 rounded-xl border transition-colors cursor-pointer flex-shrink-0 ${
            isRecording
              ? 'bg-rose-600 text-white border-rose-600 animate-pulse'
              : 'bg-slate-50 hover:bg-emerald-50 text-slate-700 border-slate-200'
          }`}
          title={isRecording ? 'Stop Voice' : `Voice Input (${voiceLang})`}
        >
          {isRecording ? <MicOff className="w-4 h-4" /> : <Mic className="w-4 h-4" />}
        </button>

        <button
          type="button"
          onClick={() => cameraInputRef.current?.click()}
          className="p-2 rounded-xl bg-slate-50 hover:bg-emerald-50 text-slate-700 border border-slate-200 transition-colors cursor-pointer flex-shrink-0"
          title="Direct Camera Capture"
        >
          <Camera className="w-4 h-4" />
        </button>

        <button
          type="button"
          onClick={() => galleryInputRef.current?.click()}
          className="p-2 rounded-xl bg-slate-50 hover:bg-emerald-50 text-slate-700 border border-slate-200 transition-colors cursor-pointer flex-shrink-0"
          title="Upload Photo / Slip"
        >
          <FileImage className="w-4 h-4" />
        </button>

        <input
          type="text"
          dir="auto"
          value={inputText}
          onChange={(e) => setInputText(e.target.value)}
          placeholder={isFueler ? 'Khata check ya fueling likhein...' : 'Type Urdu, Roman Urdu, or English...'}
          className="flex-1 min-w-0 px-3 py-2 text-xs bg-slate-50 border border-slate-200 rounded-xl focus:outline-none focus:ring-2 focus:ring-emerald-500 focus:bg-white text-slate-900"
        />

        <button
          type="submit"
          disabled={loading || (!inputText.trim() && !selectedImage)}
          className="p-2 rounded-xl bg-emerald-600 hover:bg-emerald-700 disabled:opacity-50 text-white shadow-xs transition-colors cursor-pointer flex-shrink-0"
          title="Send"
        >
          <Send className="w-4 h-4" />
        </button>
      </form>
    </div>
  );
}
