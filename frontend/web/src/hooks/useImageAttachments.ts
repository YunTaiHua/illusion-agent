import { useCallback, useRef, useState } from 'react';
import { t, type UiLanguage } from '../i18n';
import type { ImageAttachment } from '../types/protocol';

const MAX_IMAGES = 4;
const MAX_IMAGE_BYTES = 5 * 1024 * 1024;
const MAX_TOTAL_BYTES = 8 * 1024 * 1024;
const IMAGE_TYPES = new Set(['image/png', 'image/jpeg', 'image/gif', 'image/webp']);

export function imageSource(image: ImageAttachment): string {
  return `data:${image.mime};base64,${image.data}`;
}

export function useImageAttachments(scope: string, lang: UiLanguage) {
  const [drafts, setDrafts] = useState<Record<string, ImageAttachment[]>>({});
  const [pending, setPending] = useState<Record<string, number>>({});
  const [error, setError] = useState('');
  const generations = useRef<Record<string, number>>({});
  const draftRef = useRef(drafts);
  draftRef.current = drafts;
  const currentScope = useRef(scope);
  currentScope.current = scope;
  const images = drafts[scope] ?? [];

  const replace = useCallback((items: ImageAttachment[]) => {
    generations.current[scope] = (generations.current[scope] ?? 0) + 1;
    setDrafts(prev => ({ ...prev, [scope]: items }));
    setError('');
  }, [scope]);

  const remove = useCallback((id: string) => {
    setDrafts(prev => ({ ...prev, [scope]: (prev[scope] ?? []).filter(image => image.id !== id) }));
  }, [scope]);

  const consume = useCallback((ids: readonly string[]) => {
    const consumed = new Set(ids);
    setDrafts(prev => ({ ...prev, [scope]: (prev[scope] ?? []).filter(image => !consumed.has(image.id)) }));
  }, [scope]);

  const addFiles = useCallback(async (files: readonly File[]) => {
    const generation = generations.current[scope] ?? 0;
    const reserved = files.filter(file => IMAGE_TYPES.has(file.type));
    if (reserved.length !== files.length) setError(t(lang, 'image_type_error'));
    for (const file of reserved) {
      if (file.size > MAX_IMAGE_BYTES) { setError(t(lang, 'image_size_error')); continue; }
      setPending(prev => ({ ...prev, [scope]: (prev[scope] ?? 0) + 1 }));
      try {
        const dataUrl = await new Promise<string>((resolve, reject) => {
          const reader = new FileReader();
          reader.onload = () => resolve(String(reader.result));
          reader.onerror = () => reject(new Error(t(lang, 'image_read_error')));
          reader.readAsDataURL(file);
        });
        if (currentScope.current !== scope || (generations.current[scope] ?? 0) !== generation) continue;
        const existing = draftRef.current[scope] ?? [];
        if (existing.length >= MAX_IMAGES || existing.reduce((sum, image) => sum + image.size, 0) + file.size > MAX_TOTAL_BYTES) {
          setError(t(lang, 'image_total_error'));
          continue;
        }
        const image: ImageAttachment = {
          id: crypto.randomUUID(), filename: file.name || 'image.png',
          mime: file.type as ImageAttachment['mime'], size: file.size,
          data: dataUrl.slice(dataUrl.indexOf(',') + 1),
        };
        draftRef.current = { ...draftRef.current, [scope]: [...existing, image] };
        setDrafts(draftRef.current);
      } catch (reason) {
        if (currentScope.current === scope) setError(reason instanceof Error ? reason.message : String(reason));
      } finally {
        setPending(prev => ({ ...prev, [scope]: Math.max(0, (prev[scope] ?? 1) - 1) }));
      }
    }
  }, [scope, lang]);

  return { images, reading: !!pending[scope], error, addFiles, remove, replace, consume };
}
