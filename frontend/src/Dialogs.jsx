// In-app replacements for window.alert / window.confirm.
//   notify('Something happened')            → toast (type inferred: error / success / info)
//   await confirmDialog({ title, message }) → true / false
// Render <DialogHost /> once near the app root.
import React, { useEffect, useState } from 'react';
import { AnimatePresence, motion } from 'motion/react';
import { AlertTriangle, CheckCircle2, Info, XCircle, X } from 'lucide-react';

let _toastListener = null;
let _confirmListener = null;
let _toastId = 0;

const inferType = (msg) =>
  /fail|denied|could not|error|invalid|unable|not allowed|too large|unsupported/i.test(msg) ? 'error'
  : /success|sent|saved|connected|copied|done/i.test(msg) ? 'success'
  : 'info';

export function notify(message, type) {
  const msg = String(message ?? '').replace(/^[✅❌⚠️\s]+/u, '');
  _toastListener?.({ id: ++_toastId, msg, type: type || inferType(msg) });
}

export function confirmDialog({
  title = 'Are you sure?',
  message = '',
  confirmText = 'Confirm',
  cancelText = 'Cancel',
  danger = false,
} = {}) {
  return new Promise((resolve) => {
    if (!_confirmListener) return resolve(false);
    _confirmListener({ title, message, confirmText, cancelText, danger, resolve });
  });
}

const TOAST_STYLE = {
  error:   { icon: XCircle,       color: 'text-red-500',     ring: 'border-red-200 dark:border-red-900/60' },
  success: { icon: CheckCircle2,  color: 'text-emerald-500', ring: 'border-emerald-200 dark:border-emerald-900/60' },
  info:    { icon: Info,          color: 'text-primary dark:text-slate-300', ring: 'border-slate-200 dark:border-slate-700' },
};

export function DialogHost() {
  const [toasts, setToasts] = useState([]);
  const [dialog, setDialog] = useState(null);

  useEffect(() => {
    _toastListener = (t) => {
      setToasts(prev => [...prev.slice(-3), t]);
      setTimeout(() => setToasts(prev => prev.filter(x => x.id !== t.id)), 5000);
    };
    _confirmListener = (d) => setDialog(d);
    return () => { _toastListener = null; _confirmListener = null; };
  }, []);

  const close = (result) => {
    dialog?.resolve(result);
    setDialog(null);
  };

  useEffect(() => {
    if (!dialog) return;
    const onKey = (e) => {
      if (e.key === 'Escape') close(false);
      if (e.key === 'Enter') close(true);
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [dialog]);

  return (
    <>
      {/* Toasts */}
      <div className="fixed top-5 left-1/2 -translate-x-1/2 z-[300] flex flex-col items-center gap-2 pointer-events-none px-4 w-full max-w-md">
        <AnimatePresence>
          {toasts.map(t => {
            const st = TOAST_STYLE[t.type] || TOAST_STYLE.info;
            const Icon = st.icon;
            return (
              <motion.div
                key={t.id}
                layout
                initial={{ opacity: 0, y: -16, scale: 0.97 }}
                animate={{ opacity: 1, y: 0, scale: 1 }}
                exit={{ opacity: 0, y: -10, scale: 0.97 }}
                transition={{ duration: 0.22, ease: [0.22, 1, 0.36, 1] }}
                className={`pointer-events-auto w-full flex items-start gap-3 px-4 py-3 rounded-2xl bg-white dark:bg-slate-900 border ${st.ring} shadow-[0_12px_32px_-8px_rgba(15,23,42,0.25)]`}
              >
                <Icon className={`w-5 h-5 mt-0.5 shrink-0 ${st.color}`} />
                <p className="flex-1 text-sm font-medium text-slate-700 dark:text-slate-200 leading-snug break-words">{t.msg}</p>
                <button
                  onClick={() => setToasts(prev => prev.filter(x => x.id !== t.id))}
                  className="p-0.5 text-slate-400 hover:text-slate-700 dark:hover:text-slate-200 transition-colors shrink-0"
                >
                  <X className="w-4 h-4" />
                </button>
              </motion.div>
            );
          })}
        </AnimatePresence>
      </div>

      {/* Confirm dialog */}
      <AnimatePresence>
        {dialog && (
          <>
            <motion.div
              key="dlg-backdrop"
              initial={{ opacity: 0 }}
              animate={{ opacity: 1 }}
              exit={{ opacity: 0 }}
              transition={{ duration: 0.15 }}
              className="fixed inset-0 z-[310] bg-black/50 backdrop-blur-sm"
              onClick={() => close(false)}
            />
            <div className="fixed inset-0 z-[311] flex items-center justify-center p-4 pointer-events-none">
              <motion.div
                key="dlg"
                initial={{ opacity: 0, scale: 0.95, y: 10 }}
                animate={{ opacity: 1, scale: 1, y: 0 }}
                exit={{ opacity: 0, scale: 0.97, y: 6 }}
                transition={{ duration: 0.2, ease: [0.22, 1, 0.36, 1] }}
                role="alertdialog"
                aria-modal="true"
                className="pointer-events-auto w-full max-w-sm bg-white dark:bg-slate-900 rounded-3xl border border-slate-200 dark:border-slate-700 shadow-2xl p-7"
              >
                <div className={`w-11 h-11 rounded-2xl flex items-center justify-center mb-4 ${dialog.danger ? 'bg-red-50 dark:bg-red-900/20' : 'bg-slate-100 dark:bg-slate-800'}`}>
                  <AlertTriangle className={`w-5 h-5 ${dialog.danger ? 'text-red-500' : 'text-primary dark:text-slate-300'}`} />
                </div>
                <h3 className="text-lg font-black font-display tracking-tight text-slate-900 dark:text-slate-100">{dialog.title}</h3>
                {dialog.message && (
                  <p className="text-sm text-slate-500 dark:text-slate-400 mt-1.5 leading-relaxed whitespace-pre-line">{dialog.message}</p>
                )}
                <div className="flex items-center justify-end gap-2.5 mt-6">
                  <button
                    onClick={() => close(false)}
                    className="px-5 py-2.5 rounded-full border border-slate-200 dark:border-slate-700 text-slate-600 dark:text-slate-300 text-xs font-bold hover:bg-slate-50 dark:hover:bg-slate-800 active:scale-95 transition-all"
                  >
                    {dialog.cancelText}
                  </button>
                  <button
                    autoFocus
                    onClick={() => close(true)}
                    className={`px-5 py-2.5 rounded-full text-white text-xs font-bold active:scale-95 transition-all shadow-sm ${dialog.danger ? 'bg-red-500 hover:bg-red-600' : 'bg-slate-900 dark:bg-white dark:text-slate-900 hover:opacity-90'}`}
                  >
                    {dialog.confirmText}
                  </button>
                </div>
              </motion.div>
            </div>
          </>
        )}
      </AnimatePresence>
    </>
  );
}
