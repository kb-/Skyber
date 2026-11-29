// Feed Windows I420 capture or timestamped FFmpeg NUT into pinned Kyber avconv.

#include <libavcodec/avcodec.h>
#include <libavcodec/codec_par.h>
#include <libavformat/avformat.h>
#include <libavutil/error.h>
#include <libavutil/frame.h>
#include <libavutil/opt.h>
#include <libavutil/pixfmt.h>
#include <libavutil/refstruct.h>
#include <libavutil/time.h>
#include <libavconv/avconv.h>
#include <libavconv/dsink.h>
#include <libavconv/dsrc.h>
#include <libavconv/enc.h>
#include <libavconv/params.h>
#include <libavconv/usernode.h>

#include <errno.h>
#include <fcntl.h>
#include <io.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <windows.h>

#define FRAME_WIDTH 320
#define FRAME_HEIGHT 180
#define FRAME_BYTES ((size_t)FRAME_WIDTH * FRAME_HEIGHT * 3 / 2)

#define HD_WIDTH 1920
#define HD_HEIGHT 1080
#define HD_BYTES (HD_WIDTH * HD_HEIGHT * 3 / 2)
#define MAX_LIVE_FRAMES 12000

typedef struct LiveInput {
    SRWLOCK lock;
    CONDITION_VARIABLE ready;
    AVFrame *pending;
    int done;
    int status;
    volatile LONG stopped;
    uint64_t frames;
    uint64_t replaced;
    uint64_t submitted;
} LiveInput;

typedef struct ProbeGraph {
    AVConvContext *context;
    AVConvDSrc *source;
    AVConvUserNode *user_source;
    LiveInput *live;
    AVConvEncoder *encoder;
    AVConvDSink *sink;
    int started;
} ProbeGraph;

typedef struct Counters {
    uint64_t frames;
    uint64_t packets;
    uint64_t packet_bytes;
    uint64_t keyframes;
    uint64_t config_bytes;
    uint64_t config_records;
    int emit_records;
} Counters;

// Record header: type u8, PTS in microseconds u64 LE, key flag u8, length u32 LE.
// Type 1 contains H.264 codec extradata; type 2 contains one encoded media packet.
static int write_record(uint8_t type, uint64_t pts, int is_key,
                        const uint8_t *payload, uint32_t size) {
    uint8_t header[14];
    header[0] = type;
    for (unsigned i = 0; i < 8; ++i) header[1 + i] = (uint8_t)(pts >> (i * 8));
    header[9] = is_key ? 1 : 0;
    for (unsigned i = 0; i < 4; ++i) header[10 + i] = (uint8_t)(size >> (i * 8));
    if (fwrite(header, 1, sizeof(header), stdout) != sizeof(header) ||
        (size && fwrite(payload, 1, size, stdout) != size)) {
        perror("writing encoded video record");
        return -1;
    }
    return 0;
}

static void report_av_error(const char *operation, int status) {
    char message[AV_ERROR_MAX_STRING_SIZE] = {0};
    av_strerror(status, message, sizeof(message));
    fprintf(stderr, "%s: %s\n", operation, message);
}

static int read_exact(uint8_t *buffer, size_t size, int allow_clean_eof) {
    size_t offset = 0;
    while (offset < size) {
        size_t count = fread(buffer + offset, 1, size - offset, stdin);
        if (count == 0) {
            if (ferror(stdin)) {
                perror("reading camera frame stream");
                return -1;
            }
            if (allow_clean_eof && offset == 0 && feof(stdin)) return 0;
            fprintf(stderr, "truncated camera frame record\n");
            return -1;
        }
        offset += count;
    }
    return 1;
}

static long long qpc(void) {
    LARGE_INTEGER value;
    return QueryPerformanceCounter(&value) ? value.QuadPart : 0;
}

static int receive_packets(ProbeGraph *graph, Counters *counters) {
    for (;;) {
        AVConvDSinkDataPacket *data = NULL;
        int status = avconv_dsink_receive_packet(graph->sink, &data, 0);
        if (status == AVERROR(EAGAIN) || status == AVERROR_EOF) return 0;
        if (status < 0) {
            report_av_error("avconv_dsink_receive_packet", status);
            return -1;
        }
        if (data && data->type == AVCONV_DSINK_PACKET_PARAMS && data->par &&
            data->par->codec_par) {
            const AVCodecParameters *params = data->par->codec_par;
            if (params->extradata_size <= 0 || !params->extradata) {
                fprintf(stderr, "avconv encoder did not provide H.264 codec configuration\n");
                av_refstruct_unref(&data);
                return -1;
            }
            if (counters->emit_records &&
                write_record(1, 0, 0, params->extradata,
                             (uint32_t)params->extradata_size) < 0) {
                av_refstruct_unref(&data);
                return -1;
            }
            counters->config_bytes += (uint64_t)params->extradata_size;
            ++counters->config_records;
        } else if (data && data->type == AVCONV_DSINK_PACKET && data->pkt) {
            ++counters->packets;
            counters->packet_bytes += (uint64_t)data->pkt->size;
            counters->keyframes += (data->pkt->flags & AV_PKT_FLAG_KEY) != 0;
            if (counters->emit_records) {
                int64_t packet_pts = data->pkt->pts;
                int64_t pts_us;
                if (graph->live) {
                    if (packet_pts <= 0 || data->pkt->time_base.num <= 0 ||
                        data->pkt->time_base.den <= 0) {
                        fprintf(stderr, "missing live packet PTS or time base\n");
                        av_refstruct_unref(&data);
                        return -1;
                    }
                    pts_us = av_rescale_q(packet_pts, data->pkt->time_base, AV_TIME_BASE_Q);
                    fprintf(stderr, "SKYBER_HD encoded %lld %lld\n",
                            (long long)pts_us, qpc());
                } else {
                    pts_us = packet_pts == AV_NOPTS_VALUE
                        ? (int64_t)(counters->packets * 1000000 / 15)
                        : av_rescale_q(packet_pts, (AVRational){1, 15}, AV_TIME_BASE_Q) + 1;
                }
                if (data->pkt->size < 0 || pts_us < 0 ||
                    (uint64_t)data->pkt->size > UINT32_MAX ||
                    write_record(2, (uint64_t)pts_us,
                                 (data->pkt->flags & AV_PKT_FLAG_KEY) != 0,
                                 data->pkt->data, (uint32_t)data->pkt->size) < 0) {
                    av_refstruct_unref(&data);
                    return -1;
                }
            }
        }
        av_refstruct_unref(&data);
    }
}

static int pump_until_source_ready(ProbeGraph *graph, Counters *counters) {
    for (;;) {
        const AVConvProgress *progress = NULL;
        int status = avconv_wait(graph->context, INT64_MAX, 0, &progress);
        if (status < 0) {
            report_av_error("avconv_wait", status);
            return -1;
        }
        if (progress->nb_dsinks && receive_packets(graph, counters) < 0) return -1;
        for (unsigned i = 0; i < progress->nb_dsrcs; ++i)
            if (progress->dsrcs[i] == graph->source->hdl) return 0;
    }
}

static int pump_until_end(ProbeGraph *graph, Counters *counters) {
    for (;;) {
        const AVConvProgress *progress = NULL;
        int status = avconv_wait(graph->context, INT64_MAX, 0, &progress);
        if (status == AVERROR_EOF) return 0;
        if (status < 0) {
            report_av_error("avconv_wait while flushing", status);
            return -1;
        }
        if (progress->nb_dsinks && receive_packets(graph, counters) < 0) return -1;
    }
}

static int push_frame(ProbeGraph *graph, const uint8_t *pixels,
                      int64_t timestamp_us, Counters *counters) {
    AVFrame *frame = av_frame_alloc();
    int status;
    if (!frame) {
        fprintf(stderr, "could not allocate AVFrame\n");
        return -1;
    }
    frame->format = AV_PIX_FMT_YUV420P;
    frame->width = FRAME_WIDTH;
    frame->height = FRAME_HEIGHT;
    frame->pts = av_rescale_q(timestamp_us, (AVRational){1, 1000000},
                              (AVRational){1, 15});
    frame->time_base = (AVRational){1, 15};
    status = av_frame_get_buffer(frame, 32);
    if (status < 0) {
        report_av_error("av_frame_get_buffer", status);
        av_frame_free(&frame);
        return -1;
    }
    status = av_frame_make_writable(frame);
    if (status < 0) {
        report_av_error("av_frame_make_writable", status);
        av_frame_free(&frame);
        return -1;
    }

    const size_t y_size = (size_t)FRAME_WIDTH * FRAME_HEIGHT;
    const size_t chroma_size = y_size / 4;
    for (int row = 0; row < FRAME_HEIGHT; ++row)
        memcpy(frame->data[0] + row * frame->linesize[0],
               pixels + (size_t)row * FRAME_WIDTH, FRAME_WIDTH);
    for (int row = 0; row < FRAME_HEIGHT / 2; ++row) {
        memcpy(frame->data[1] + row * frame->linesize[1],
               pixels + y_size + (size_t)row * (FRAME_WIDTH / 2), FRAME_WIDTH / 2);
        memcpy(frame->data[2] + row * frame->linesize[2],
               pixels + y_size + chroma_size + (size_t)row * (FRAME_WIDTH / 2),
               FRAME_WIDTH / 2);
    }

    for (;;) {
        status = avconv_dsrc_send_frame(graph->source, frame, 0);
        if (status != AVERROR(EAGAIN)) break;
        if (pump_until_source_ready(graph, counters) < 0) {
            av_frame_free(&frame);
            return -1;
        }
    }
    av_frame_free(&frame);
    if (status < 0) {
        report_av_error("avconv_dsrc_send_frame", status);
        return -1;
    }
    return 0;
}

static void generate_synthetic_frame(uint8_t *pixels, unsigned frame_number) {
    const size_t y_size = (size_t)FRAME_WIDTH * FRAME_HEIGHT;
    const size_t chroma_size = y_size / 4;
    for (int row = 0; row < FRAME_HEIGHT; ++row) {
        for (int column = 0; column < FRAME_WIDTH; ++column)
            pixels[(size_t)row * FRAME_WIDTH + column] =
                (uint8_t)(16 + (column + row + frame_number * 2) % 220);
    }
    memset(pixels + y_size, 96 + frame_number % 32, chroma_size);
    memset(pixels + y_size + chroma_size, 160 - frame_number % 32, chroma_size);
}

// A separate reader owns the blocking demux work. Only the graph worker takes
// frames from the latest-frame slot, and only the main thread drains the sink.
static int read_nut(void *opaque, uint8_t *buffer, int size) {
    LiveInput *live = opaque;
    if (InterlockedCompareExchange(&live->stopped, 0, 0)) return AVERROR_EXIT;
    DWORD count = 0;
    if (!ReadFile(GetStdHandle(STD_INPUT_HANDLE), buffer, (DWORD)size, &count, NULL)) {
        DWORD error = GetLastError();
        if (error == ERROR_BROKEN_PIPE || error == ERROR_HANDLE_EOF) return AVERROR_EOF;
        return error == ERROR_OPERATION_ABORTED ? AVERROR_EXIT : AVERROR(EIO);
    }
    return count ? (int)count : AVERROR_EOF;
}

static int live_read_packets(LiveInput *live, AVFormatContext *format) {
    if (format->nb_streams != 1) return AVERROR_INVALIDDATA;
    AVStream *stream = format->streams[0];
    AVCodecParameters *params = stream->codecpar;
    if (params->codec_type != AVMEDIA_TYPE_VIDEO || params->codec_id != AV_CODEC_ID_RAWVIDEO ||
        params->codec_tag != MKTAG('I', '4', '2', '0') ||
        (params->format != AV_PIX_FMT_NONE && params->format != AV_PIX_FMT_YUV420P) ||
        params->width != HD_WIDTH ||
        params->height != HD_HEIGHT || stream->time_base.num <= 0 || stream->time_base.den <= 0)
        return AVERROR_INVALIDDATA;
    AVPacket *packet = av_packet_alloc();
    if (!packet) return AVERROR(ENOMEM);
    int64_t first = AV_NOPTS_VALUE, last = 0;
    int status;
    while ((status = av_read_frame(format, packet)) >= 0) {
        if (packet->stream_index != 0 || packet->size != HD_BYTES ||
            (packet->flags & AV_PKT_FLAG_CORRUPT) ||
            packet->pts == AV_NOPTS_VALUE || live->frames >= MAX_LIVE_FRAMES) {
            status = AVERROR_INVALIDDATA;
            break;
        }
        int64_t timestamp = av_rescale_q(packet->pts, stream->time_base, AV_TIME_BASE_Q);
        if (first == AV_NOPTS_VALUE) first = timestamp;
        // FFmpeg starts at zero. Bound the timeline before subtracting.
        if (first < 0 || timestamp < first || timestamp - first > 360000000LL) {
            status = AVERROR_INVALIDDATA;
            break;
        }
        int64_t pts = timestamp - first + 1;
        if (pts <= last) {
            status = AVERROR_INVALIDDATA;
            break;
        }
        last = pts;
        long long ingress = qpc();
        AVFrame *frame = av_frame_alloc();
        if (!frame) {
            status = AVERROR(ENOMEM);
            break;
        }
        frame->format = AV_PIX_FMT_YUV420P;
        frame->width = HD_WIDTH;
        frame->height = HD_HEIGHT;
        frame->time_base = AV_TIME_BASE_Q;
        frame->pts = pts;
        frame->sample_aspect_ratio = (AVRational){1, 1};
        frame->color_range = params->color_range;
        frame->colorspace = params->color_space;
        frame->color_primaries = params->color_primaries;
        frame->color_trc = params->color_trc;
        const size_t luma = HD_WIDTH * HD_HEIGHT;
        // Reference the packet buffer directly. All three planes are contiguous
        // and the demuxer owns and pads this allocation.
        frame->buf[0] = av_buffer_ref(packet->buf);
        if (!frame->buf[0]) {
            av_frame_free(&frame);
            status = AVERROR(ENOMEM);
            break;
        }
        frame->data[0] = packet->data;
        frame->data[1] = packet->data + luma;
        frame->data[2] = packet->data + luma + luma / 4;
        frame->linesize[0] = HD_WIDTH;
        frame->linesize[1] = frame->linesize[2] = HD_WIDTH / 2;
        av_packet_unref(packet);
        fprintf(stderr, "SKYBER_HD ingress %lld %lld\n", (long long)pts, ingress);
        AcquireSRWLockExclusive(&live->lock);
        if (live->pending) {
            ++live->replaced;
            av_frame_free(&live->pending);
        }
        live->pending = frame;
        ++live->frames;
        WakeConditionVariable(&live->ready);
        ReleaseSRWLockExclusive(&live->lock);
    }
    av_packet_free(&packet);
    return status == AVERROR_EOF && live->frames && !format->pb->error ? 0 : status;
}

static DWORD WINAPI live_reader(void *opaque) {
    LiveInput *live = opaque;
    AVFormatContext *format = avformat_alloc_context();
    uint8_t *buffer = av_malloc(65536);
    AVIOContext *io = buffer ? avio_alloc_context(buffer, 65536, 0, live, read_nut, NULL, NULL) : NULL;
    int status = AVERROR(ENOMEM);
    if (format && io) {
        io->seekable = 0;
        format->pb = io;
        format->flags |= AVFMT_FLAG_CUSTOM_IO;
        status = avformat_open_input(&format, NULL, av_find_input_format("nut"), NULL);
        if (status >= 0) status = live_read_packets(live, format);
    }
    avformat_close_input(&format);
    if (io) av_freep(&io->buffer);
    else av_free(buffer);
    avio_context_free(&io);
    AcquireSRWLockExclusive(&live->lock);
    live->done = 1;
    live->status = status;
    WakeConditionVariable(&live->ready);
    ReleaseSRWLockExclusive(&live->lock);
    return 0;
}

static void stop_live_source(AVConvUserNode *node) {
    LiveInput *live = node->opaque;
    AcquireSRWLockExclusive(&live->lock);
    InterlockedExchange(&live->stopped, 1);
    WakeConditionVariable(&live->ready);
    ReleaseSRWLockExclusive(&live->lock);
}

static int live_source(AVConvUserNode *node) {
    LiveInput *live = node->opaque;
    int sent_parameters = 0;
    for (;;) {
        AcquireSRWLockExclusive(&live->lock);
        while (!live->pending && !live->done &&
               !InterlockedCompareExchange(&live->stopped, 0, 0))
            SleepConditionVariableSRW(&live->ready, &live->lock, INFINITE, 0);
        AVFrame *frame = live->pending;
        live->pending = NULL;
        int stopped = (int)InterlockedCompareExchange(&live->stopped, 0, 0);
        int status = live->status;
        ReleaseSRWLockExclusive(&live->lock);
        if (!frame || stopped || status < 0) {
            av_frame_free(&frame);
            return stopped ? AVERROR_EXIT : status;
        }
        if (!sent_parameters) {
            AVConvFrameParams *params = avconv_frame_params_alloc();
            if (!params) {
                av_frame_free(&frame);
                return AVERROR(ENOMEM);
            }
            params->frame->format = frame->format;
            params->frame->width = frame->width;
            params->frame->height = frame->height;
            params->frame->time_base = frame->time_base;
            params->frame_rate = (AVRational){30, 1};
            status = av_frame_copy_props(params->frame, frame);
            if (status >= 0)
                status = avconv_usernode_send_frame_params(node, node->outputs[0], &params, 0);
            if (status < 0) {
                avconv_frame_params_free(&params);
                av_frame_free(&frame);
                return status;
            }
            sent_parameters = 1;
        }
        status = avconv_usernode_send_frame(node, node->outputs[0], frame, 0);
        av_frame_free(&frame);
        if (status < 0) return status;
        ++live->submitted;
    }
}

static int create_graph(ProbeGraph *graph) {
    int status;
    graph->context = avconv_alloc();
    if (!graph->context) {
        fprintf(stderr, "avconv_alloc failed\n");
        return -1;
    }
    AVConvHandle source_handle;
    if (graph->live) {
        status = avconv_usernode_create(graph->context, &graph->user_source,
                                       AVCONV_USER_NODE_FLAG_NO_THROTTLE);
        if (status < 0) goto fail_source;
        graph->user_source->opaque = graph->live;
        graph->user_source->thread_func = live_source;
        graph->user_source->async_stop = stop_live_source;
        status = avconv_usernode_add_output(graph->user_source,
                                           AVCONV_HANDLE_PAYLOAD_FRAME, AVMEDIA_TYPE_VIDEO, 0);
        if (status < 0) goto fail_source;
        status = avconv_usernode_init(graph->user_source);
        if (status < 0) goto fail_source;
        source_handle = graph->user_source->outputs[0]->hdl;
    } else {
        status = avconv_dsrc_create(graph->context, &graph->source,
                                    AVCONV_HANDLE_PAYLOAD_FRAME, AVMEDIA_TYPE_VIDEO, 0);
        if (status < 0) goto fail_source;
        status = avconv_dsrc_init(graph->source);
        if (status < 0) goto fail_source;
        source_handle = graph->source->hdl;
    }
    status = avconv_enc_create(graph->context, &graph->encoder,
                               avcodec_find_encoder_by_name("libx264"), 0);
    if (status < 0) goto fail_encoder;
    AVCodecContext *codec = graph->encoder->enc_ctx;
    codec->width = graph->live ? HD_WIDTH : FRAME_WIDTH;
    codec->height = graph->live ? HD_HEIGHT : FRAME_HEIGHT;
    codec->pix_fmt = AV_PIX_FMT_YUV420P;
    codec->time_base = graph->live ? AV_TIME_BASE_Q : (AVRational){1, 15};
    codec->framerate = (AVRational){graph->live ? 30 : 15, 1};
    codec->bit_rate = graph->live ? 6000000 : 500000;
    codec->gop_size = graph->live ? 60 : 30;
    codec->max_b_frames = 0;
    status = av_opt_set(codec->priv_data, "preset", "ultrafast", 0);
    if (status < 0) goto fail_options;
    status = av_opt_set(codec->priv_data, "tune", "zerolatency", 0);
    if (status < 0) goto fail_options;
    // Keep zerolatency's constant-rate rate-control model. The optional VFR
    // model holds a frame for the next PTS. Frame and packet PTS still use
    // the microsecond time base and preserve the actual input cadence.
    codec->flags |= AV_CODEC_FLAG_GLOBAL_HEADER;
    status = avconv_enc_init(graph->encoder);
    if (status < 0) goto fail_encoder_init;
    status = avconv_dsink_create(graph->context, &graph->sink,
                                 AVCONV_HANDLE_PAYLOAD_PACKET, AVMEDIA_TYPE_VIDEO, 0);
    if (status < 0) goto fail_sink;
    status = avconv_dsink_init(graph->sink);
    if (status < 0) goto fail_sink_init;
    status = avconv_connect(graph->context, source_handle,
                            graph->encoder->hdl_in, 0);
    if (status < 0) goto fail_connect_in;
    status = avconv_connect(graph->context, graph->encoder->hdl_out,
                            graph->sink->hdl, 0);
    if (status < 0) goto fail_connect_out;
    if (graph->live) {
        status = avconv_node_queue_size(graph->context, graph->encoder->hdl_in, 1, 0);
        if (status < 0) goto fail_start;
        status = avconv_node_queue_size(graph->context, graph->sink->hdl, 2, 0);
        if (status < 0) goto fail_start;
    }
    status = avconv_start(graph->context, 0);
    if (status < 0) goto fail_start;
    graph->started = 1;
    return 0;

fail_start:
fail_connect_out:
fail_connect_in:
fail_sink_init:
fail_sink:
fail_encoder_init:
fail_options:
fail_encoder:
fail_source:
    report_av_error("creating Kyber avconv graph", status);
    return -1;
}

static void destroy_graph(ProbeGraph *graph) {
    if (!graph->context) return;
    if (graph->started) avconv_stop(graph->context, NULL);
    avconv_free(&graph->context);
}

int main(int argc, char **argv) {
    ProbeGraph graph = {0};
    Counters counters = {0};
    uint8_t timestamp_bytes[8];
    uint8_t pixels[FRAME_BYTES];
    unsigned synthetic_frames = 0;
    int result = 1;
    LiveInput live = {0};
    HANDLE reader = NULL;

    for (int i = 1; i < argc; ++i) {
        if (strcmp(argv[i], "--emit") == 0) {
            counters.emit_records = 1;
        } else if (strcmp(argv[i], "--nut-hd") == 0) {
            graph.live = &live;
        } else if (strcmp(argv[i], "--synthetic") == 0 && i + 1 < argc) {
            char *end = NULL;
            unsigned long parsed = strtoul(argv[++i], &end, 10);
            if (!end || *end || parsed == 0 || parsed > 9000) {
                fprintf(stderr, "--synthetic requires a frame count from 1 to 9000\n");
                return 64;
            }
            synthetic_frames = (unsigned)parsed;
        } else {
            fprintf(stderr, "usage: probe [--emit] [--synthetic FRAMES | --nut-hd]\n");
            return 64;
        }
    }
    if (graph.live && synthetic_frames) return 64;
    if (counters.emit_records) {
        static const uint8_t magic[8] = {'S', 'K', 'Y', 'A', 'V', 'C', '0', '1'};
        if (_setmode(_fileno(stdout), _O_BINARY) == -1 ||
            setvbuf(stdout, NULL, _IONBF, 0) != 0 ||
            fwrite(magic, 1, sizeof(magic), stdout) != sizeof(magic)) {
            perror("opening encoded video output");
            return 1;
        }
    }
    if (_setmode(_fileno(stdin), _O_BINARY) == -1) {
        perror("setting binary camera input mode");
        goto done;
    }
    if (create_graph(&graph) < 0) goto done;
    if (graph.live) {
        reader = CreateThread(NULL, 0, live_reader, &live, 0, NULL);
        if (!reader) {
            fprintf(stderr, "could not start NUT capture reader\n");
            goto done;
        }
        if (pump_until_end(&graph, &counters) == 0) result = 0;
        goto done;
    }
    if (synthetic_frames) {
        for (unsigned i = 0; i < synthetic_frames; ++i) {
            generate_synthetic_frame(pixels, i);
            uint64_t timestamp = (uint64_t)i * 1000000 / 15;
            if (push_frame(&graph, pixels, (int64_t)timestamp, &counters) < 0)
                goto done;
            ++counters.frames;
        }
    } else {
        for (;;) {
            int read_status = read_exact(timestamp_bytes, sizeof(timestamp_bytes), 1);
            if (read_status == 0) break;
            if (read_status < 0) goto done;
            read_status = read_exact(pixels, sizeof(pixels), 0);
            if (read_status < 0) goto done;
            uint64_t timestamp = 0;
            for (unsigned i = 0; i < sizeof(timestamp_bytes); ++i)
                timestamp |= (uint64_t)timestamp_bytes[i] << (i * 8);
            if (push_frame(&graph, pixels, (int64_t)timestamp, &counters) < 0)
                goto done;
            ++counters.frames;
        }
    }
    for (;;) {
        int status = avconv_dsrc_send_frame(graph.source, NULL, 0);
        if (status != AVERROR(EAGAIN)) {
            if (status < 0) {
                report_av_error("signaling camera stream end", status);
                goto done;
            }
            break;
        }
        if (pump_until_source_ready(&graph, &counters) < 0) goto done;
    }
    if (pump_until_end(&graph, &counters) < 0) goto done;
    result = counters.frames && counters.packets && counters.config_records ? 0 : 2;
done:
    destroy_graph(&graph);
    if (reader) {
        InterlockedExchange(&live.stopped, 1);
        // Retry cancellation if the reader was between its stop check and ReadFile.
        while (WaitForSingleObject(reader, 25) == WAIT_TIMEOUT)
            CancelSynchronousIo(reader);
        CloseHandle(reader);
        av_frame_free(&live.pending);
        if (live.status < 0) {
            report_av_error("reading 1080p NUT input", live.status);
            result = 1;
        }
        counters.frames = live.frames;
        fprintf(stderr, "SKYBER_HD counts %llu %llu %llu %llu\n",
                (unsigned long long)live.frames, (unsigned long long)live.replaced,
                (unsigned long long)live.submitted, (unsigned long long)counters.packets);
        if (!counters.frames || !counters.packets || !counters.config_records) result = 2;
    }
    fprintf(counters.emit_records ? stderr : stdout,
            "{\"frames\": %llu, \"packets\": %llu, \"encoded_bytes\": %llu, \"keyframes\": %llu, \"codec_config_bytes\": %llu}\n",
            (unsigned long long)counters.frames,
            (unsigned long long)counters.packets,
            (unsigned long long)counters.packet_bytes,
            (unsigned long long)counters.keyframes,
            (unsigned long long)counters.config_bytes);
    return result;
}
