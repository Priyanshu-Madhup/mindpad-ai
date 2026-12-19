import { useEffect, useRef, useState } from 'react';
import { motion, AnimatePresence } from 'motion/react';
import { Target } from 'lucide-react';

// Accuracy slider (0–100):
//   < 33.33   Low      chunks capped at 512 tokens
//   33.33–66.66 Balanced  dynamic chunking
//   ≥ 66.67   High     dynamic chunking + reranking
export const accuracyTier = (v) => (v < 100 / 3 ? 'Low' : v < 200 / 3 ? 'Balanced' : 'High');

// Light grey → pitch black in light mode; dark grey → white in dark modes so it stays visible.
const shade = (v, dark) => {
  const t = v / 100;
  const l = dark ? Math.round(75 + 180 * t) : Math.round(212 * (1 - t));
  return `rgb(${l},${l},${l})`;
};

export default function AccuracyControl({ value, onChange }) {
  const [open, setOpen] = useState(false);
  const [dragging, setDragging] = useState(false);
  const trackRef = useRef(null);
  const wrapRef = useRef(null);

  const setFromPointer = (clientX) => {
    const r = trackRef.current?.getBoundingClientRect();
    if (!r) return;
    onChange(Math.round(Math.max(0, Math.min(1, (clientX - r.left) / r.width)) * 100));
  };

  useEffect(() => {
    if (!open) return;
    const onDown = (e) => { if (!wrapRef.current?.contains(e.target)) setOpen(false); };
    document.addEventListener('pointerdown', onDown);
    return () => document.removeEventListener('pointerdown', onDown);
  }, [open]);

  const tier = accuracyTier(value);
  const vars = { '--acc-l': shade(value, false), '--acc-d': shade(value, true) };

  return (
    <div ref={wrapRef} className="relative" style={vars}>
      <button
        type="button"
        onClick={() => setOpen(o => !o)}
        title={`Accuracy: ${tier}`}
        aria-label="Accuracy"
        className="p-2 rounded-xl transition-all bg-slate-100 dark:bg-white/10 hover:bg-slate-200 dark:hover:bg-white/15 shadow-sm"
      >
        <Target className="w-4 h-4 text-(--acc-l) dark:text-(--acc-d) transition-colors" />
      </button>

      <AnimatePresence>
        {open && (
          <motion.div
            initial={{ opacity: 0, y: 6, scale: 0.97 }}
            animate={{ opacity: 1, y: 0, scale: 1 }}
            exit={{ opacity: 0, y: 6, scale: 0.97 }}
            transition={{ duration: 0.15 }}
            className="absolute bottom-full right-0 mb-2 z-50 w-64 rounded-2xl border border-slate-200 dark:border-slate-700 bg-white dark:bg-slate-800 black:bg-black shadow-xl px-4 py-3"
          >
            <div className="flex items-center justify-between mb-3">
              <span className="text-[10px] uppercase tracking-widest font-bold text-slate-400 dark:text-slate-500">Accuracy</span>
              <span className="text-xs font-semibold text-slate-700 dark:text-slate-200">{tier}</span>
            </div>

            <div
              ref={trackRef}
              className="relative h-2 rounded-full bg-slate-200 dark:bg-slate-600 cursor-pointer touch-none select-none"
              onPointerDown={(e) => { e.currentTarget.setPointerCapture(e.pointerId); setDragging(true); setFromPointer(e.clientX); }}
              onPointerMove={(e) => { if (dragging) setFromPointer(e.clientX); }}
              onPointerUp={() => setDragging(false)}
              onPointerCancel={() => setDragging(false)}
            >
              <div className="absolute inset-y-0 left-0 rounded-full bg-(--acc-l) dark:bg-(--acc-d)" style={{ width: `${value}%` }} />
              <div
                role="slider"
                tabIndex={0}
                aria-valuemin={0}
                aria-valuemax={100}
                aria-valuenow={value}
                onKeyDown={(e) => {
                  if (e.key === 'ArrowRight') onChange(Math.min(100, value + 5));
                  if (e.key === 'ArrowLeft') onChange(Math.max(0, value - 5));
                }}
                className={`absolute top-1/2 w-5 h-5 -translate-x-1/2 -translate-y-1/2 rounded-full border-2 border-white dark:border-slate-800 shadow-md bg-(--acc-l) dark:bg-(--acc-d) ring-1 ring-slate-300 dark:ring-slate-500 outline-none ${dragging ? 'cursor-grabbing scale-110' : 'cursor-grab'} transition-transform`}
                style={{ left: `${value}%` }}
              />
            </div>

            <div className="flex justify-between mt-2 text-[10px] text-slate-400 dark:text-slate-500">
              <span>Low</span><span>Balanced</span><span>High</span>
            </div>
          </motion.div>
        )}
      </AnimatePresence>
    </div>
  );
}
