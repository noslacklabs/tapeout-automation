// Self-checking test for uart_fifo, usable on the RTL and on a gate-level netlist (it only uses the ports).
// The serial line is written and read here with plain delays, not with the design's own transmitter or receiver.
// Prints one PASS/FAIL line per behaviour.
`timescale 1ns/1ps
module uart_fifo_tb;
    parameter real HALF = 10.0;               // half the chip.toml clock period, in ns
    localparam CPB = 16;
    real bit_ns, rate;
    reg clk = 1'b0, rst_n = 1'b0, tx_valid = 1'b0, rxd = 1'b1, rx_ready = 1'b0, clear_errors = 1'b0;
    reg [11:0] clks_per_bit = CPB;
    reg [7:0] tx_data = 8'd0;
    wire tx_ready, txd, rx_valid, rx_overrun, rx_frame_error;
    wire [7:0] rx_data;
    uart_fifo dut (.clk(clk), .rst_n(rst_n), .clks_per_bit(clks_per_bit), .tx_data(tx_data), .tx_valid(tx_valid),
        .tx_ready(tx_ready), .txd(txd), .rxd(rxd), .rx_data(rx_data), .rx_valid(rx_valid), .rx_ready(rx_ready),
        .rx_overrun(rx_overrun), .rx_frame_error(rx_frame_error), .clear_errors(clear_errors));
    always #(HALF) clk = ~clk;

    integer errors, i, k, accepted;
    task verdict(input [8*56-1:0] what); begin
        if (errors == 0) $display("PASS: %0s", what);
        else             $display("FAIL: %0s (%0d errors)", what, errors);
        errors = 0;
    end endtask

    // Monitor: records every frame on txd, checking the level early, in the middle and late in each bit, and that
    // every edge inside a frame is a whole number of bit times from the start edge, to within half a clock.
    reg [7:0] seen [0:63];
    integer seen_n = 0, shape_errors = 0, m;
    reg [9:0] frame;
    reg monitor = 1'b0, in_frame = 1'b0;
    real start, off;
    always @(txd) if (!in_frame) start = $realtime;
    else if (monitor) begin
        off = ($realtime - start) / bit_ns;
        off = (off - $rtoi(off + 0.5)) * bit_ns;
        if (off > HALF || off < -HALF) shape_errors = shape_errors + 1;
    end
    always @(negedge txd) if (monitor) begin
        for (m = 0; m < 10; m = m + 1) begin
            #(bit_ns/8)   frame[m] = txd; in_frame = 1'b1;
            #(bit_ns*3/8) if (txd !== frame[m]) shape_errors = shape_errors + 1;
            #(bit_ns*3/8) if (txd !== frame[m]) shape_errors = shape_errors + 1;
            if (m < 9) #(bit_ns/8);
        end
        in_frame = 1'b0;
        if (frame[0] !== 1'b0 || frame[9] !== 1'b1) shape_errors = shape_errors + 1;
        seen[seen_n] = frame[8:1];
        seen_n = seen_n + 1;
    end

    task reset; begin
        rst_n = 1'b0; tx_valid = 1'b0; rx_ready = 1'b0; clear_errors = 1'b0; rxd = 1'b1;
        repeat (3) @(negedge clk);
        rst_n = 1'b1;
        @(negedge clk);
    end endtask

    task send(input [7:0] value); begin        // one byte into the transmit FIFO, waiting for room
        while (tx_ready !== 1'b1) @(negedge clk);
        tx_data = value; tx_valid = 1'b1;
        @(negedge clk) tx_valid = 1'b0;
    end endtask

    task line(input [7:0] value, input stop); integer b; begin   // one frame on rxd at rate * the nominal bit time
        rxd = 1'b0; #(bit_ns*rate);
        for (b = 0; b < 8; b = b + 1) begin rxd = value[b]; #(bit_ns*rate); end
        rxd = stop; #(bit_ns*rate);
        rxd = 1'b1;
    end endtask

    task take(input [7:0] value); begin        // one byte out of the receive FIFO, which must already be there
        @(negedge clk);
        if (rx_valid !== 1'b1 || rx_data !== value) errors = errors + 1;
        rx_ready = 1'b1;
        @(negedge clk) rx_ready = 1'b0;
    end endtask

    task settle; begin #(bit_ns); @(negedge clk); end endtask

    initial begin #(HALF*400000.0) $display("FAIL: the test took too long"); $finish; end

    initial begin
        errors = 0; rate = 1.0; bit_ns = 2.0 * HALF * CPB;
        reset;
        if (txd !== 1'b1 || tx_ready !== 1'b1 || rx_valid !== 1'b0 || rx_overrun !== 1'b0 || rx_frame_error !== 1'b0)
            errors = errors + 1;
        verdict("idle state after reset");

        monitor = 1'b1;
        send(8'h55); send(8'h00); send(8'hff); send(8'h93);
        #(bit_ns*42);
        if (seen_n !== 4 || seen[0] !== 8'h55 || seen[1] !== 8'h00 || seen[2] !== 8'hff || seen[3] !== 8'h93) errors = errors + 1;
        if (shape_errors !== 0) errors = errors + 1;
        verdict("transmitted frames have the right bits and timing");

        // Offer a byte on every clock: 1 goes to the transmitter, 8 fill the FIFO, the rest must be refused.
        seen_n = 0; accepted = 0;
        @(negedge clk);
        for (i = 0; i < 14; i = i + 1) begin
            tx_data = 8'hc0 + accepted; tx_valid = 1'b1;
            if (tx_ready === 1'b1) accepted = accepted + 1;
            @(negedge clk);
        end
        tx_valid = 1'b0;
        if (accepted !== 9 || tx_ready !== 1'b0) errors = errors + 1;
        #(bit_ns*92);
        if (seen_n !== 9 || shape_errors !== 0) errors = errors + 1;
        for (i = 0; i < 9; i = i + 1) if (seen[i] !== 8'hc0 + i) errors = errors + 1;
        verdict("full transmit FIFO refuses bytes and keeps order");

        #3.3;                                  // from here rxd changes away from the clock edges
        for (k = 0; k < 256; k = k + 1) begin line(k, 1'b1); take(k); #3.3; end
        if (rx_overrun !== 1'b0 || rx_frame_error !== 1'b0) errors = errors + 1;
        verdict("all 256 byte values are received");

        for (k = 0; k < 8; k = k + 1) line(8'ha0 + k, 1'b1);
        settle;
        if (rx_overrun !== 1'b0) errors = errors + 1;
        line(8'hee, 1'b1); settle;
        if (rx_overrun !== 1'b1) errors = errors + 1;
        for (k = 0; k < 8; k = k + 1) take(8'ha0 + k);
        if (rx_valid !== 1'b0 || rx_overrun !== 1'b1) errors = errors + 1;
        clear_errors = 1'b1; @(negedge clk) clear_errors = 1'b0;
        if (rx_overrun !== 1'b0) errors = errors + 1;
        verdict("overrun keeps the 8 oldest bytes and is reported");

        line(8'h3c, 1'b0); #(bit_ns*2); settle;
        if (rx_valid !== 1'b0 || rx_frame_error !== 1'b1) errors = errors + 1;
        clear_errors = 1'b1; @(negedge clk) clear_errors = 1'b0;
        line(8'h3d, 1'b1); settle; take(8'h3d);
        if (rx_frame_error !== 1'b0) errors = errors + 1;
        rxd = 1'b0; #(bit_ns*25);              // a break: line held at 0 for longer than two frames
        rxd = 1'b1; #(bit_ns*2); @(negedge clk);
        if (rx_valid !== 1'b0 || rx_frame_error !== 1'b1) errors = errors + 1;
        clear_errors = 1'b1; @(negedge clk) clear_errors = 1'b0;
        line(8'h3e, 1'b1); settle; take(8'h3e);
        verdict("byte with a bad stop bit is dropped and reported");

        rxd = 1'b0; #(bit_ns*0.3) rxd = 1'b1; #(bit_ns*12); @(negedge clk);
        if (rx_valid !== 1'b0 || rx_frame_error !== 1'b0) errors = errors + 1;
        line(8'h81, 1'b1); settle; take(8'h81);
        verdict("short low pulse is not taken as a start bit");

        rate = 1.03; for (k = 0; k < 4; k = k + 1) line(8'h55 ^ (k*8'h5b), 1'b1);
        settle;      for (k = 0; k < 4; k = k + 1) take(8'h55 ^ (k*8'h5b));
        rate = 0.97; for (k = 0; k < 4; k = k + 1) line(8'haa ^ (k*8'h5b), 1'b1);
        settle;      for (k = 0; k < 4; k = k + 1) take(8'haa ^ (k*8'h5b));
        rate = 1.0;
        if (rx_frame_error !== 1'b0) errors = errors + 1;
        verdict("sender 3 percent slow or fast is received");

        seen_n = 0;                            // both directions at once, at another baud rate
        clks_per_bit = 12'd37; bit_ns = 2.0 * HALF * 37;
        fork
            for (i = 0; i < 6; i = i + 1) send(8'h10 + 7*i);
            for (k = 0; k < 6; k = k + 1) line(8'he0 - 9*k, 1'b1);
        join
        #(bit_ns*8); @(negedge clk);
        for (k = 0; k < 6; k = k + 1) take(8'he0 - 9*k);
        if (seen_n !== 6 || shape_errors !== 0) errors = errors + 1;
        for (i = 0; i < 6; i = i + 1) if (seen[i] !== 8'h10 + 7*i) errors = errors + 1;
        verdict("both directions together at another baud rate");

        monitor = 1'b0;
        @(negedge clk);
        for (i = 0; i < 4; i = i + 1) send(8'h00);
        line(8'h77, 1'b1);
        reset;                                 // in the middle of a frame, with bytes in both FIFOs
        if (txd !== 1'b1 || rx_valid !== 1'b0) errors = errors + 1;
        repeat (37*12) @(negedge clk) if (txd !== 1'b1) errors = errors + 1;
        #3.3 line(8'h42, 1'b1); settle; take(8'h42);
        verdict("reset empties both FIFOs and stops the transmitter");
        $finish;
    end
endmodule
