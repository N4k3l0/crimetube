import React from "react";
import { useCurrentFrame, useVideoConfig, interpolate, Img, staticFile } from "remotion";

type Effect = "zoom-in" | "zoom-out" | "pan-left" | "pan-right" | "pan-up" | "pan-down" | "ken-burns";

interface Props {
  src: string;
  effect?: Effect;
  intensity?: number; // 1-10, default 5
  overlayText?: string;
}

/**
 * ZoomPan — Ken Burns effect on images and video stills.
 * Adapted from HyperEdit. Provides subtle cinematic motion on static frames.
 */
export const ZoomPan: React.FC<Props> = ({
  src,
  effect = "ken-burns",
  intensity = 5,
  overlayText,
}) => {
  const frame = useCurrentFrame();
  const { durationInFrames } = useVideoConfig();

  const progress = interpolate(frame, [0, durationInFrames], [0, 1], {
    extrapolateRight: "clamp",
  });

  // Scale intensity to zoom amount (1.03 at intensity 1, up to 1.3 at intensity 10)
  const zoomAmount = 1 + (intensity / 10) * 0.27 + 0.03;
  const panDistance = intensity * 1.5; // percentage

  const getTransform = (): React.CSSProperties => {
    switch (effect) {
      case "zoom-in": {
        const scale = interpolate(progress, [0, 1], [1, zoomAmount]);
        return { transform: `scale(${scale})` };
      }
      case "zoom-out": {
        const scale = interpolate(progress, [0, 1], [zoomAmount, 1]);
        return { transform: `scale(${scale})` };
      }
      case "pan-left": {
        const x = interpolate(progress, [0, 1], [0, -panDistance]);
        return { transform: `scale(1.1) translateX(${x}%)` };
      }
      case "pan-right": {
        const x = interpolate(progress, [0, 1], [0, panDistance]);
        return { transform: `scale(1.1) translateX(${x}%)` };
      }
      case "pan-up": {
        const y = interpolate(progress, [0, 1], [0, -panDistance]);
        return { transform: `scale(1.1) translateY(${y}%)` };
      }
      case "pan-down": {
        const y = interpolate(progress, [0, 1], [0, panDistance]);
        return { transform: `scale(1.1) translateY(${y}%)` };
      }
      case "ken-burns":
      default: {
        const scale = interpolate(progress, [0, 1], [1, zoomAmount]);
        const x = interpolate(progress, [0, 1], [0, panDistance * 0.3]);
        const y = interpolate(progress, [0, 1], [0, -panDistance * 0.2]);
        return { transform: `scale(${scale}) translate(${x}%, ${y}%)` };
      }
    }
  };

  // Overlay text fade
  const textOpacity = overlayText
    ? interpolate(frame, [durationInFrames * 0.1, durationInFrames * 0.25], [0, 1], {
        extrapolateLeft: "clamp",
        extrapolateRight: "clamp",
      })
    : 0;

  return (
    <div style={{ width: "100%", height: "100%", overflow: "hidden", position: "relative" }}>
      <div
        style={{
          width: "100%",
          height: "100%",
          ...getTransform(),
        }}
      >
        <Img
          src={staticFile(src)}
          style={{
            width: "100%",
            height: "100%",
            objectFit: "cover",
          }}
        />
      </div>

      {/* Vignette */}
      <div
        style={{
          position: "absolute",
          top: 0,
          left: 0,
          width: "100%",
          height: "100%",
          background: "radial-gradient(ellipse at center, transparent 60%, rgba(0,0,0,0.4) 100%)",
          pointerEvents: "none",
        }}
      />

      {/* Optional overlay text */}
      {overlayText && (
        <div
          style={{
            position: "absolute",
            bottom: 60,
            left: 60,
            right: 60,
            color: "#fff",
            fontSize: 36,
            fontFamily: "Inter, Arial, sans-serif",
            fontWeight: 700,
            textShadow: "2px 2px 8px rgba(0,0,0,0.8)",
            opacity: textOpacity,
            backdropFilter: "blur(2px)",
          }}
        >
          {overlayText}
        </div>
      )}
    </div>
  );
};
