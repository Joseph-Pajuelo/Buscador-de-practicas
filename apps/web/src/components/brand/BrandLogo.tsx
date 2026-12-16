'use client';

import React from 'react';

export const BRAND_NAME = 'Chapa tu práctica';
export const BRAND_TAGLINE = 'Prácticas Perú';

export interface BrandMarkProps {
  size?: 'xs' | 'sm' | 'md';
  className?: string;
}

const SIZE_CLASSES: Record<NonNullable<BrandMarkProps['size']>, string> = {
  xs: 'h-5 w-5',
  sm: 'h-8 w-8',
  md: 'h-10 w-10',
};

/**
 * Custom Chapa tu práctica geometric vector emblem:
 * Cobalt & deep-navy origami launch plane paired with an emerald momentum spark.
 */
export function BrandMark({ size = 'md', className = '' }: BrandMarkProps) {
  return (
    <svg
      viewBox="0 0 64 64"
      fill="none"
      aria-hidden="true"
      className={`${SIZE_CLASSES[size]} shrink-0 ${className}`.trim()}
    >
      <rect width="64" height="64" rx="16" fill="#F8FAFC" />
      <rect
        x="3"
        y="3"
        width="58"
        height="58"
        rx="14"
        stroke="#2563EB"
        strokeWidth="4.5"
      />
      {/* Upper wing */}
      <path d="M13 31 L50 14 L28 38 Z" fill="#2563EB" />
      {/* Lower wing */}
      <path d="M31.5 41.5 L50 14 L40 50 Z" fill="#2563EB" />
      {/* Center shadow fold */}
      <path d="M28 38 L50 14 L31.5 41.5 L28 47 Z" fill="#0F172A" />
      {/* Momentum emerald spark */}
      <path
        d="M17 40.5 L18.3 43.7 L21.5 45 L18.3 46.3 L17 49.5 L15.7 46.3 L12.5 45 L15.7 43.7 Z"
        fill="#10B981"
      />
      <circle cx="22.5" cy="49.5" r="1.7" fill="#10B981" />
    </svg>
  );
}
