import React from "react";
import { useCurrentFrame, useVideoConfig, spring, interpolate } from "remotion";

type AnimationStyle = "typewriter" | "bounce" | "fade-up" | "word-by-word";
type Position = "center" | "top" | "bottom";

interface Props {
  text: string;
  style?: AnimationStyle;
  color?: string;
  fontSize?: number;
  fontFamily?: string;
  position?: Position;
}

export const AnimatedText: React.FC<Props> = ({
  text,
  style = "bounce",
  color = "#ffffff",
  fontSize = 72,
  fontFamily = "Inter, Arial Black, sans-serif",
  position = "center",
}) => {
  const frame = useCurrentFrame();
  const { fps, durationInFrames } = useVideoConfig();

  const positionStyle: React.CSSProperties = {
    display: "flex",
    alignItems:
      position === "top" ? "flex-start" : position === "bottom" ? "flex-end" : "center",
    justifyContent: "center",
    width: "100%",
    height: "100%",
    padding: position === "top" ? "60px 0 0" : position === "bottom" ? "0 0 120px" : "0",
  };

  // Exit fade
  const exitOpacity = interpolate(
    frame,
    [durationInFrames - fps * 0.5, durationInFrames],
    [1, 0],
    { extrapolateLeft: "clamp", extrapolateRight: "clamp" }
  );

  const renderText = () => {
    switch (style) {
      case "typewriter": {
        const progress = interpolate(frame, [0, durationInFrames * 0.7], [0, 1], {
          extrapolateRight: "clamp",
        });
        const chars = Math.floor(text.length * progress);
        return <span>{text.slice(0, chars)}</span>;
      }
      case "bounce": {
        const scale = spring({ frame, fps, config: { damping: 10, stiffness: 100, mass: 0.5 } });
        return <span style={{ transform: `scale(${scale})`, display: "inline-block" }}>{text}</span>;
      }
      case "fade-up": {
        const opacity = interpolate(frame, [0, 20], [0, 1], { extrapolateRight: "clamp" });
        const translateY = interpolate(frame, [0, 20], [30, 0], { extrapolateRight: "clamp" });
        return (
          <span style={{ opacity, transform: `translateY(${translateY}px)`, display: "inline-block" }}>
            {text}
          </span>
        );
      }
      case "word-by-word": {
        const words = text.split(" ");
        return (
          <span>
            {words.map((word, i) => {
              const delay = i * 5;
              const wordScale = spring({
                frame: frame - delay,
                fps,
                config: { damping: 12, stiffness: 200 },
              });
              const wordOpacity = interpolate(frame - delay, [0, 5], [0, 1], {
                extrapolateLeft: "clamp",
                extrapolateRight: "clamp",
              });
              return (
                <span
                  key={i}
                  style={{
                    display: "inline-block",
                    transform: `scale(${Math.max(0, wordScale)})`,
                    opacity: Math.max(0, wordOpacity),
                    marginRight: 12,
                  }}
                >
                  {word}
                </span>
              );
            })}
          </span>
        );
      }
      default:
        return <span>{text}</span>;
    }
  };

  return (
    <div style={{ ...positionStyle, position: "absolute", top: 0, left: 0, opacity: exitOpacity }}>
      <div
        style={{
          color,
          fontSize,
          fontFamily,
          fontWeight: 900,
          textShadow: "2px 2px 8px rgba(0,0,0,0.5), 0 0 40px rgba(0,0,0,0.3)",
          textAlign: "center",
          lineHeight: 1.2,
        }}
      >
        {renderText()}
      </div>
    </div>
  );
};
