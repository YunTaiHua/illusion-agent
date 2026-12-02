import { t, type UiLanguage } from '../i18n';
import { imageSource } from '../hooks/useImageAttachments';
import type { ImageAttachment } from '../types/protocol';
import { openImagePreview } from '../utils/imagePreview';
import { CloseIcon } from './icons';

export default function ImageAttachments({ images, lang, onRemove }: {
  images: readonly ImageAttachment[];
  lang: UiLanguage;
  onRemove?: (id: string) => void;
}) {
  if (!images.length) return null;
  return (
    <div className="flex max-w-full flex-wrap gap-2 py-1">
      {images.map(image => (
        <div key={image.id} className="flex min-w-0 max-w-[200px] items-center gap-2 rounded-lg border border-border-light bg-surface-card-alt p-1.5">
          <button type="button" onClick={() => openImagePreview(imageSource(image))} className="h-10 w-10 shrink-0 overflow-hidden rounded-md cursor-zoom-in" title={image.filename}>
            <img src={imageSource(image)} alt={image.filename} className="h-full w-full object-cover" />
          </button>
          <div className="min-w-0 text-left">
            <div className="truncate text-xs text-content-primary" title={image.filename}>{image.filename}</div>
            <div className="mt-0.5 text-[10px] text-content-disabled">{Math.max(1, Math.round(image.size / 1024))} KB</div>
          </div>
          {onRemove && <button type="button" onClick={() => onRemove(image.id)} aria-label={`${t(lang, 'remove_image')} ${image.filename}`} className="shrink-0 rounded p-1 text-content-disabled hover:text-danger cursor-pointer"><CloseIcon className="h-3 w-3" /></button>}
        </div>
      ))}
    </div>
  );
}
