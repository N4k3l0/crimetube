import React from "react";
import { useCurrentFrame, useVideoConfig, spring, interpolate } from "remotion";

export const TitleCard: React.FC<{ text: string; subtitle?: string }> = ({
  text,
  subtitle,
}) => {
  const frame = useCurrentFrame();
  const { fps } = useVideoConfig();

  const titleScale = spring({ frame, fps, config: { damping: 12, stiffness: 100 } });
  const subtitleOpacity = interpolate(frame, [fps * 0.8, fps * 1.5], [0, 1], {
    extrapolateLeft: "clamp",
    extrapolateRight: "clamp",
  });

  return (
    <div
      style={{
        display: "flex",
        flexDirection: "column",
        alignItems: "center",
        justifyContent: "center",
        width: "100%",
        height: "100%",
        backgroundColor: "#000",
      }}
    >
      <h1
        style={{
          color: "#fff",
          fontSize: 96,
          fontFamily: "Inter, Arial, sans-serif",
          fontWeight: 900,
          letterSpacing: "-2px",
          textTransform: "uppercase",
          transform: `scale(${titleScale})`,
          textShadow: "0 4px 20px rgba(255,255,255,0.3)",
        }}
      >
        {text}
      </h1>
      {subtitle && (
        <p
          style={{
            color: "#aaa",
            fontSize: 32,
            fontFamily: "Inter, Arial, sans-serif",
            fontWeight: 400,
            letterSpacing: "4px",
            textTransform: "uppercase",
            opacity: subtitleOpacity,
            marginTop: 16,
          }}
        >
          {subtitle}
        </p>
      )}
    </div>
  );
};
