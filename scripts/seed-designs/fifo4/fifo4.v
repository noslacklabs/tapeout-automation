module fifo4 (
    input  wire       clk,
    input  wire       rst_n,
    input  wire       push,
    input  wire       pop,
    input  wire [7:0] din,
    output wire [7:0] dout,
    output wire       full,
    output wire       empty
);
    reg [7:0] mem0, mem1, mem2, mem3;
    reg [1:0] rd, wr;
    reg [2:0] count;
    wire do_push = push && count != 3'd4;
    wire do_pop  = pop && count != 3'd0;
    always @(posedge clk) begin
        if (!rst_n) begin
            rd <= 2'd0; wr <= 2'd0; count <= 3'd0;
            mem0 <= 8'd0; mem1 <= 8'd0; mem2 <= 8'd0; mem3 <= 8'd0;
        end else begin
            if (do_push) begin
                case (wr)
                    2'd0: mem0 <= din;
                    2'd1: mem1 <= din;
                    2'd2: mem2 <= din;
                    default: mem3 <= din;
                endcase
                wr <= wr + 2'd1;
            end
            if (do_pop) rd <= rd + 2'd1;
            count <= count + (do_push ? 3'd1 : 3'd0) - (do_pop ? 3'd1 : 3'd0);
        end
    end
    assign dout = rd == 2'd0 ? mem0 : rd == 2'd1 ? mem1 : rd == 2'd2 ? mem2 : mem3;
    assign full = count == 3'd4;
    assign empty = count == 3'd0;
endmodule
