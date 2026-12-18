"use client";

import { useState } from "react";
import { api, useApi } from "@/lib/api";
import { ago, dt, STATUS_LABEL } from "@/lib/format";
import VideoDetail, { Thumb } from "@/components/VideoDetail";
import { Badge, Button, Card, Empty, ErrorBox, PageHeader, statusTone, useAction } from "@/components/ui";

const TABS = [
  { key: "", label: "Все" },
  { key: "planned,scripted,seo_ready,rendered", label: "В производстве" },
  { key: "ready,publishing", label: "Готовы" },
  { key: "failed", label: "С ошибкой" },
  { key: "published", label: "Опубликованные" },
];
const STEPS = ["planned", "scripted", "seo_ready", "rendered", "ready", "published"];

function Progress({ status, stage }: { status: string; stage: string | null }) {
  const idx = status === "publishing" ? 4 : STEPS.indexOf(status);
  return (
    <div className="flex items-center gap-1" title={STATUS_LABEL[status] ?? status}>
      {STEPS.map((s, i) => (
        <span key={s} className={`h-1.5 w-6 rounded-full ${status === "failed" ? "bg-bad/40" : i <= idx ? "bg-brand" : "bg-line"} ${stage && i === idx + 1 ? "animate-pulse bg-brand/60" : ""}`} />
      ))}
    </div>
  );
}

export default function StudioPage() {
  const [tab, setTab] = useState("");
  const [open, setOpen] = useState<number | null>(null);
  const [sel, setSel] = useState<number[]>([]);
  const { busy, run } = useAction();
  const { data, error, reload } = useApi<any>(`/api/videos?limit=60${tab ? `&status=${tab}` : ""}`, { every: 8000 });

  const ids: number[] = (data?.items ?? []).map((v: any) => v.id);
  const picked = sel.filter((i) => ids.includes(i));
  const toggle = (id: number) => setSel((c) => (c.includes(id) ? c.filter((x) => x !== id) : [...c, id]));
  const delSelected = () => {
    if (!picked.length) return;
    if (!confirm(`Удалить выбранные видео (${picked.length})? Опубликованные будут удалены и с YouTube-канала. Отменить нельзя.`)) return;
    run("sel", () => api("/api/videos/delete-selected", { method: "POST", body: { ids: picked } }).then((r) => { setSel([]); reload(); if (r?.failed) throw new Error(`Удалено ${r.deleted}, не удалось удалить с YouTube: ${r.failed}. ${r.error ?? ""}`); return r; }), "Выбранные видео удалены");
  };

  return (
    <>
      <PageHeader title="Видеостудия" subtitle="Каждое видео проходит путь: сценарий → SEO → рендер → обложка → публикация. Нажмите на строку, чтобы увидеть детали." actions={
          <Button variant="danger" busy={busy === "wipe"} onClick={() => { if (confirm("Удалить ВСЕ видео, включая опубликованные? Они будут удалены и из студии, и с YouTube-канала. Отменить это нельзя.")) run("wipe", () => api("/api/videos/delete-all", { method: "POST" }).then((r) => { reload(); if (r?.failed) throw new Error(`Удалено ${r.deleted}, не удалось удалить с YouTube: ${r.failed}. ${r.error ?? ""}`); return r; }), "Все видео удалены"); }}>
            Удалить все видео
          </Button>
        }
      />
      <div className="mb-3 flex flex-wrap gap-1">
        {TABS.map((t) => (
          <button key={t.label} onClick={() => setTab(t.key)} className={`rounded-lg px-3 py-1.5 text-sm ${tab === t.key ? "bg-brand/25 text-white" : "text-muted hover:bg-white/5 hover:text-ink"}`}>{t.label}</button>
        ))}
      </div>
      {ids.length > 0 && (
        <div className="mb-3 flex flex-wrap items-center gap-2 text-sm">
          <Button variant="ghost" onClick={() => setSel(picked.length === ids.length ? [] : ids)}>{picked.length === ids.length ? "Снять выбор" : "Выбрать все"}</Button>
          {picked.length > 0 && <Button variant="danger" busy={busy === "sel"} onClick={delSelected}>Удалить выбранные ({picked.length})</Button>}
        </div>
      )}
      {error && !data && <ErrorBox>{error}</ErrorBox>}
      <Card>
        {data && data.items.length === 0 && <Empty>Здесь пока нет видео. Планировщик создаёт их автоматически, либо воспользуйтесь кнопкой «Создать видео» в AI-режиссёре.</Empty>}
        <ul className="divide-y divide-line">
          {data?.items.map((v: any) => (
            <li key={v.id} className="flex items-center gap-3">
              <input type="checkbox" aria-label="Выбрать видео" checked={sel.includes(v.id)} onChange={() => toggle(v.id)} className="h-5 w-5 shrink-0 accent-[#6d5efc]" />
              <button onClick={() => setOpen(v.id)} className="flex w-full items-center gap-4 py-3 text-left hover:bg-white/[0.02]">
                <Thumb id={v.id} has={v.has_thumbnail} />
                <div className="min-w-0 flex-1">
                  <div className="truncate font-medium">{v.format === "long" && <span className="mr-1.5 rounded bg-[#6d5efc]/20 px-1.5 py-0.5 text-[10px] font-semibold uppercase text-[#a79bff]">длинное</span>}{v.title}</div>
                  <div className="mt-1 flex flex-wrap items-center gap-2 text-xs text-muted">
                    <Badge tone={statusTone(v.status)}>{STATUS_LABEL[v.status] ?? v.status}</Badge>
                    {v.processing_stage && <Badge tone="info">⟳ {v.processing_stage}</Badge>}
                    <span>план: {dt(v.scheduled_at, { short: true })}</span>
                    <span>обновлено: {ago(v.updated_at)}</span>
                  </div>
                  {v.error && <div className="mt-1 truncate text-xs text-bad">{v.error}</div>}
                </div>
                <div className="hidden sm:block"><Progress status={v.status} stage={v.processing_stage} /></div>
              </button>
            </li>
          ))}
        </ul>
      </Card>
      <VideoDetail id={open} onClose={() => setOpen(null)} onChanged={reload} />
    </>
  );
}
